"""Command line for the GRIP work tracker."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from lib.claude_dir import get_claude_dir


# v1 tracks GRIP only (V>> 2026-12-15). The git side always scans this checkout's
# worktrees, so another repository's pull requests would share its card IDs and links.
REPO = "grip-platform/GRIP"


def _run_scan(state_dir, repo_root, mode):
    scanner = importlib.import_module("lib.work_scan")
    now = datetime.now(timezone.utc)
    return scanner.scan(state_dir=state_dir, repo_root=repo_root, repo=REPO, now=now, mode=mode)


def _append_jsonl(path, obj):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        if hasattr(os, "fchmod"):  # absent on Windows before Python 3.13
            os.fchmod(fd, 0o600)
        stream.write(json.dumps(obj) + "\n")


def _card_id(title):
    words = [re.sub("[^a-z0-9]", "", word) for word in title.lower().split()]
    digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:6]
    return "card:" + "-".join([word for word in words if word][:5] + [digest])


def _link(args, folder):
    if args.public_url is not None:
        if not args.id.startswith("pr:"):
            print("a public URL attaches to a merged pull request: link pr:N, and link a "
                  "manual card to its pull request with --evidence-of", file=sys.stderr)
            return 2
        if not args.public_url.startswith("https://"):
            print("public URL must start with https://", file=sys.stderr)
            return 2
        record = {"id": args.id, "public_url": args.public_url, "markers": args.marker}
    elif args.marker:
        print("--marker requires --public-url", file=sys.stderr)
        return 2
    else:
        record = {"id": args.id, "evidence_of": args.evidence_of}
    _append_jsonl(folder / "links.jsonl", record)
    return 0


def _serve(folder, port):
    host = "127.0.0.1"
    module = importlib.import_module("lib.work_server")
    server = module.make_server(folder, host=host, port=port)
    try:
        print(f"http://{host}:{server.server_address[1]}/", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _stored_evidence(folder, card_id):
    """The card's evidence as the store last recorded it, without fields left at their
    defaults; a scan's board.json carries none. probe_ok defaults to None, so a failed
    probe (False) is kept."""
    tracker = importlib.import_module("lib.work_tracker")
    stored = tracker.load_latest(folder).get(card_id)
    if stored is None:
        return None
    defaults = vars(tracker.Evidence())
    return {key: value for key, value in vars(stored.evidence).items() if value != defaults[key]}


def _show(folder, cards, card_id):
    card = next((item for item in cards if item["id"] == card_id), None)
    if card is None:
        print("no such card")
        return 1
    for field in ("state", "reason", "flags", "url"):
        value = card.get(field)
        print(f"{field}: {value if isinstance(value, str) else json.dumps(value)}")
    print(f"evidence: {json.dumps(card.get('evidence') or _stored_evidence(folder, card_id))}")
    return 0


def _read(args, folder, repo_root):
    try:
        board = json.loads((folder / "board.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("no scan yet: run grip-work scan")
        return 1
    board["now"] = datetime.now(timezone.utc).isoformat()  # judge live or STOPPED now, not at the scan

    cards = board.get("cards") or []
    if args.command == "list":
        for card in cards:
            if args.state is None or card["state"] == args.state:
                print(card["state"], card["id"], " ".join(card["title"].splitlines()))
    elif args.command == "show":
        return _show(folder, cards, args.id)
    else:
        views = importlib.import_module("lib.work_views")
        if args.command == "kanban":
            print(json.dumps(views.to_kanban(board)))
        else:
            print(views.render_text(board, width=args.width))
            if args.open:
                show, page = repo_root / "bin/grip-show", folder / "board.html"
                if not show.is_file():
                    print(f"bin/grip-show is missing; open {page} yourself", file=sys.stderr)
                    return 1
                return subprocess.run([str(show), str(page)]).returncode
    return 0


def _parser():
    parser = argparse.ArgumentParser(prog="grip-work")
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan")
    scan.add_argument("--mode", choices=("static", "server"), default="static")
    board = commands.add_parser("board")
    board.add_argument("--open", action="store_true")
    board.add_argument("--width", type=int, default=100)
    commands.add_parser("serve").add_argument("--port", type=int, default=9111)
    commands.add_parser("list").add_argument("--state")
    commands.add_parser("show").add_argument("id")
    commands.add_parser("kanban")
    commands.add_parser("add").add_argument("title")
    link = commands.add_parser("link")
    link.add_argument("id")
    target = link.add_mutually_exclusive_group(required=True)
    target.add_argument("--public-url")
    target.add_argument("--evidence-of")
    link.add_argument("--marker", action="append", default=[])
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    repo_root = Path(get_claude_dir())
    state_dir = repo_root / "state/work-tracker"
    if args.command == "scan":
        summary = _run_scan(state_dir, repo_root, args.mode)
        for state, count in summary["counts"].items():
            print(f"{state}: {count}")
        print("Mac-only:", summary["mac_only"])
        print("stuck:", summary["stuck"])
        for problem in summary["problems"]:
            print(problem)
        return 0
    if args.command == "serve":
        return _serve(state_dir, args.port)
    if args.command == "add":
        key = _card_id(args.title)
        _append_jsonl(state_dir / "manual.jsonl", {"id": key, "title": args.title})
        print(key)
        return 0
    if args.command == "link":
        return _link(args, state_dir)
    return _read(args, state_dir, repo_root)


if __name__ == "__main__":
    sys.exit(main())
