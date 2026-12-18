"""Show the operator's pending questions: the board, the parked board, or the expired ones.

    grip-pending            # everything waiting on the operator, across every session
    grip-pending parked     # what the answer watcher has parked
    grip-pending expired    # the questions unanswered for over 7 days (GRIP#10202)

The boards count expired questions in one line and never list them, because they
are not current work. A reply that names one by its ref still reaches it, so
`expired` lists them on request. Reading a board answers nothing and changes
nothing: the store is opened through its reader role only.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from lib.claude_dir import get_claude_dir  # noqa: E402
from lib.pending_question import PendingReader, board, expired_board, parked_board  # noqa: E402

VIEWS = {"board": board, "parked": parked_board, "expired": expired_board}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grip-pending", description="Show the operator's pending questions.")
    parser.add_argument("view", nargs="?", default="board", choices=sorted(VIEWS),
                        help="board (the default), parked, or expired")
    parser.add_argument("--store", type=Path, default=None,
                        help="the store file (default: <CLAUDE_DIR>/state/pending-questions.json)")
    args = parser.parse_args(argv)
    # The reader role has no method that writes, so this command cannot change the store.
    store = PendingReader(args.store or get_claude_dir() / "state" / "pending-questions.json")
    try:
        print(VIEWS[args.view](store), flush=True)
    except BrokenPipeError:
        # A reader such as `head` stopped early (GRIP#10243). That ends the output and
        # is not an error. Point stdout at devnull, so the flush at exit cannot raise again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


if __name__ == "__main__":
    sys.exit(main())
