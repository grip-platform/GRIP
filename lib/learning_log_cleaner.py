#!/usr/bin/env python3
"""Remove the repeats from GRIP's learning log that nothing refers to.

The learning-janitor agent runs this. Its old inline script compared two fields that most
entries do not have: on 2026-12-14, on a copy, it cut a log of 2,695 entries to 11 and
reported success.

``lib/insights_dedup.py`` decides what a repeat is: the same ``text``, word for word. Other
entries refer to most repeats by id, so those stay. This file does the reading and writing
around that rule: it reports first, it stops at a line it cannot read, and it makes a backup
before it changes anything.

Usage: learning_log_cleaner.py [--apply] [--file PATH]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.atomic_write import atomic_write  # noqa: E402
from lib.claude_dir import get_claude_dir  # noqa: E402
from lib.file_lock import FileLock  # noqa: E402
from lib.insights_dedup import dedup  # noqa: E402

LINKS = ("consolidated_into", "consolidated_from", "related_to")


def _named_ids(entries: list[dict]) -> set[str]:
    """Every id that some entry refers to."""
    links = (entry.get(link) or [] for entry in entries for link in LINKS)
    return {name for link in links for name in ([link] if isinstance(link, str) else link)}


def free_repeats(entries: list[dict]) -> set[int]:
    """Positions of the repeats that no entry refers to."""
    best = {entry["_at"] for entry in dedup([{**entry, "_at": at} for at, entry in enumerate(entries)])}
    named = _named_ids(entries)
    return {at for at, entry in enumerate(entries) if at not in best and entry.get("id") not in named}


def _read(path: Path) -> tuple[str, list[str], list[dict]]:
    """The file's text, its lines and its entries. Raises ValueError at a line it cannot read."""
    text = path.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    entries = [json.loads(line) for line in lines]
    if not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("a line holds JSON that is not an entry")
    return text, lines, entries


def _remove(path: Path) -> tuple[int, Path]:
    """Remove the free repeats under the log's own lock. Returns how many went, and the backup."""
    with FileLock(path, timeout=10, sidecar=True):
        text, lines, entries = _read(path)
        gone = free_repeats(entries)
        backup = path.with_name(f"{path.name}.before-clean-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
        backup.write_text(text, encoding="utf-8")
        kept = "".join(line + "\n" for at, line in enumerate(lines) if at not in gone)
        now = path.read_text(encoding="utf-8")
        if not now.startswith(text):
            raise RuntimeError("the log changed while this ran, so nothing was removed")
        atomic_write(path, kept + now[len(text):])
    return len(gone), backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove the repeats from the learning log that nothing refers to")
    parser.add_argument("--apply", action="store_true", help="remove them, after a backup; without this, only report")
    parser.add_argument("--file", type=Path, default=get_claude_dir() / "learning" / "insights.jsonl")
    args = parser.parse_args(argv)
    try:
        _, lines, entries = _read(args.file)
        # lib/insights_dedup.py alone decides what a repeat is; this file only reads, counts and writes around it.
        repeats, free = len(entries) - len(dedup(entries)), len(free_repeats(entries))
        print(f"[learning-janitor] {len(lines)} entries, {repeats} repeats, {free} that nothing refers to")
        if args.apply and free:
            gone, backup = _remove(args.file)
            print(f"[learning-janitor] removed {gone}, backup in {backup}")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"[learning-janitor] stopped, nothing removed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
