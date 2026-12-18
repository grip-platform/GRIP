"""Keep a memory index within its size limits without losing a line of it.

``MEMORY.md`` is the index every session loads: one pointer line for each record
file in the same folder. It has room for a limited number of lines and
characters, so a full index has to give some up. This module decides which lines
leave, and writes them word for word to an archive file. Its caller,
``lib/unified_memory_brief.py``, writes the shorter index after that.

Which lines leave:

* Pointers leave first, in this order:

  1. a pointer whose record file is gone,
  2. a pointer to a project or reference note that was last changed more than
     three days ago,
  3. every other pointer.

  In each of the three, the one whose record was changed longest ago goes first. A
  session looks a note up when its topic comes up, and the search reads the record
  itself, so the note is found without its pointer. A ruling is different: a session
  has to see it without knowing that there is one to look for. No search reads a
  private record, so its pointer stays as long as a ruling's.
* A line's place in the index does not count. Until 2026-12-04 the index was cut
  from the bottom, where every session appends, so a full index lost its newest
  pointer first.
* When the lines that are not pointers fill the index by themselves, no number of
  pointers would make room for them. Those other lines then leave, from the
  bottom up, and the pointers stay.
* The lines the caller names never leave (the brief block and the pinned block),
  and neither does a link to ``MEMORY-archives.md``.
* Nothing leaves when even that would not make the index fit.

Where they go: ``MEMORY-archive-<UTC date>-cut-by-the-size-cap.md`` in the same
folder, which ``MEMORY-archives.md`` lists once. One archive file names a record
once. A second, different pointer to the same record goes to a file with ``-2``
after the same name.

Locks: the caller holds the index's sidecar lock. This module then takes the
archive file's, lets it go, and takes the one of ``MEMORY-archives.md``. Any code
that needs more than one of them takes them in that order.
"""

from __future__ import annotations

import bisect
import math
import posixpath
import re
import sys
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from file_lock import locked_read_modify_write  # noqa: E402
from memory_record import is_private, kind  # noqa: E402

ARCHIVES_LIST = "MEMORY-archives.md"
ARCHIVE_WORD = "cut-by-the-size-cap"

#: The line that leads from an index to its archives, for an index that has none.
ARCHIVES_POINTER = f"- [Archives: pointers moved out of this index when it was full]({ARCHIVES_LIST})"

# The index's own lock is held while this module waits for an archive's. The other
# writers of the index give up after 5 or 10 seconds, so a wait here ends well before.
ARCHIVE_LOCK_TIMEOUT_S = 2

# A pointer is a bullet that starts with a link to a .md file, whatever follows
# the link. The lines around it may be prose, a heading or a task.
_POINTER_RE = re.compile(r'^\s*[-*+]\s+\[[^\]]+\]\(([^)\s]+\.md)(?:\s+"[^"]*")?\)')
_ARCHIVES_LINK_RE = re.compile(rf"\]\((?:\./)?{re.escape(ARCHIVES_LIST)}[)\s#]")

#: The kinds of record a session looks up when it needs them.
_NOTE_KINDS = frozenset({"project", "reference"})

#: A note that was changed more recently than this is still in use.
IN_USE_NS = 3 * 24 * 60 * 60 * 10**9

_LIST_HEADING = """\
# Archives of MEMORY.md

Each file below holds lines that were moved out of MEMORY.md because it was full.
The records themselves are still in this folder.
"""


def _archive_heading(day: str) -> str:
    return f"""\
# Archive: lines moved out of MEMORY.md by its size cap, {day}

MEMORY.md has room for a limited number of lines and characters. When it is full,
the pointers a session can best do without move here, word for word. No record was
changed or deleted. To bring a pointer back, copy its line to MEMORY.md and save its
record again, because a record that was changed just now is among the last to move."""


class IndexCannotFit(Exception):
    """Raised when an index is too long even without every line that may leave it."""


def pointer_target(line: str) -> str | None:
    """The .md file a bullet starts with a link to, or None when the line is not a pointer."""
    match = _POINTER_RE.match(line)
    return match.group(1) if match else None


def _record(line: str) -> str | None:
    """The record file a pointer names. None for any other line, a link to a web page included."""
    target = pointer_target(line)
    return None if target is None or "://" in target else posixpath.normpath(target)


def links_to_archives(line: str) -> bool:
    """True when ``line`` links to the list of archive files."""
    return _ARCHIVES_LINK_RE.search(line) is not None


@dataclass(frozen=True)
class Limits:
    """How much an index may hold, its newlines included."""

    lines: int
    chars: int

    def hold(self, lines: Sequence[str]) -> bool:
        return len(lines) <= self.lines and sum(map(len, lines)) + len(lines) <= self.chars


@dataclass(frozen=True)
class Entry:
    """A part of an index that leaves it whole: where it stands, what it says, and
    the record it points at. ``record`` is None for a line that is not a pointer."""

    at: tuple[int, ...]
    text: str
    record: str | None


def _entries(lines: Sequence[str], stays: Collection[int]) -> list[Entry]:
    """Every part of the index that may leave it, in file order.

    The indented lines straight below a pointer continue it, so they leave with it.
    Left behind, they would read as part of the pointer above.
    """
    entries: list[Entry] = []
    for at, line in enumerate(lines):
        if at in stays or links_to_archives(line):
            continue
        record = _record(line)
        above = entries[-1] if entries else None
        indented = line[:1].isspace() and bool(line.strip())
        if record is None and indented and above and above.record and above.at[-1] == at - 1:
            entries[-1] = Entry((*above.at, at), f"{above.text}\n{line}", above.record)
        else:
            entries.append(Entry((at,), line, record))
    return entries


def _changed_at(memory_dir: Path, record: str) -> float:
    """When a record file was last changed; earlier than any real time when it is gone."""
    try:
        return (memory_dir / record).stat().st_mtime_ns
    except (OSError, ValueError):  # ValueError: a name no file can have
        return -math.inf


def _is_note(path: Path) -> bool:
    """True for a project or reference record that a search can find.

    A record that names no kind, or that cannot be read, counts as a ruling, because a
    ruling that leaves too early costs more than a note that stays too long.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return False
    return kind(text) in _NOTE_KINDS and not is_private(text)


def _turn(memory_dir: Path, record: str, now_ns: int) -> tuple[int, float]:
    """When a pointer has to leave: the smallest is the first (see the module's docstring)."""
    changed = _changed_at(memory_dir, record)
    if changed == -math.inf:
        return 1, changed
    settled = now_ns - changed > IN_USE_NS
    return (2 if settled and _is_note(memory_dir / record) else 3), changed


def _now_ns() -> int:
    """This moment, in the unit of a file's time."""
    return time.time_ns()


def without(lines: Sequence[str], moved: Collection[Entry]) -> list[str]:
    """``lines`` less the moved entries, and less the blank lines that set them apart.

    Blank lines at the end go as well. They are not content, and an index that is
    exactly at its limit must not look over it because of one.
    """
    def needed(line: str) -> bool:
        """False for a blank line that a gap has put below another blank line, or on top."""
        return bool(line.strip()) or not gap or bool(kept and kept[-1].strip())

    gone = {at for entry in moved for at in entry.at}
    kept: list[str] = []
    gap = False
    for at, line in enumerate(lines):
        if at in gone:
            gap = True
        elif needed(line):
            kept.append(line)
            gap = False
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def entries_to_move(
    lines: Sequence[str], stays: Collection[int], memory_dir: Path, limits: Limits
) -> list[Entry]:
    """The fewest entries that have to leave for the index to fit, in file order.

    ``stays`` holds the positions of the lines that never leave. The module's
    docstring says which of the others go first. Two records of the same age leave
    in file order, because a session appends below the lines it found.

    Raises IndexCannotFit when the index would be too long without all of them.
    """
    def fits(moved: Collection[Entry]) -> bool:
        return limits.hold(without(lines, moved))

    if fits([]):
        return []
    entries = _entries(lines, stays)
    now_ns = _now_ns()
    pointers = sorted((entry for entry in entries if entry.record),
                      key=lambda entry: _turn(memory_dir, entry.record, now_ns))
    others = [entry for entry in reversed(entries) if not entry.record]
    order = pointers + others if fits(pointers) else others + pointers
    if not fits(order):
        raise IndexCannotFit("the lines that always stay are over the limit by themselves")
    count = bisect.bisect_left(range(len(order)), True, key=lambda n: fits(order[:n]))
    return sorted(order[:count], key=lambda entry: entry.at)


def _utc_day() -> str:
    """Today's date in UTC, so two machines name the archive of one moment the same."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def archive(memory_dir: Path, moved: Sequence[Entry]) -> dict[str, list[str]]:
    """Write every moved entry to an archive file; the records each file now names.

    It returns once each entry is on disk, in a file that ``MEMORY-archives.md``
    lists. Otherwise it raises OSError or LockTimeoutError, and the caller must
    leave the index whole. A run that stops after this and before the index is
    written leaves the lines in both places. The next run finds them in the archive
    and adds nothing.
    """
    day = _utc_day()
    pointers = [entry for entry in moved if entry.record]
    others = "\n".join(entry.text for entry in moved if not entry.record).strip("\n")
    others = others if others.strip() else ""  # blank lines alone are nothing to keep
    placed: dict[str, list[str]] = {}
    while pointers or others:
        number = f"-{len(placed) + 1}" if placed else ""
        name = f"MEMORY-archive-{day}-{ARCHIVE_WORD}{number}.md"
        placed[name], pointers = _write_archive(memory_dir / name, day, pointers, others)
        _list_archive(memory_dir / ARCHIVES_LIST, name, day)
        others = ""
    return placed


def _holds(text: str, block: str) -> bool:
    """True when ``block`` stands in ``text`` as whole lines."""
    return f"\n{block}\n" in f"\n{text}\n"


def _write_archive(
    path: Path, day: str, pointers: Sequence[Entry], others: str
) -> tuple[list[str], list[Entry]]:
    """Add to one archive file what it does not hold yet.

    Returns the records it names now, and the pointers it cannot take: those whose
    record it already names in other words.
    """
    named_here: list[str] = []
    left: list[Entry] = []

    def add(text: str) -> str | None:
        named = {_record(line) for line in text.split("\n")}
        new: list[str] = []
        for entry in pointers:
            known = entry.text in new or _holds(text, entry.text)
            if not known and entry.record in named:
                left.append(entry)
                continue
            if not known:
                new.append(entry.text)
                named.add(entry.record)
            named_here.append(entry.record)
        blocks = ["\n".join(new)] if new else []
        if others and not _holds(text, others):
            blocks.append(others)
        if not blocks:
            return None
        return "\n\n".join([text.rstrip("\n") or _archive_heading(day), *blocks]) + "\n"

    locked_read_modify_write(path, add, timeout=ARCHIVE_LOCK_TIMEOUT_S)
    return named_here, left


def _list_archive(path: Path, name: str, day: str) -> None:
    """Name an archive file in ``MEMORY-archives.md``, unless it is there already."""
    line = f"- [Archive: lines moved out of MEMORY.md by its size cap, {day}]({name})"

    def add(text: str) -> str | None:
        if name in text:
            return None
        return "\n".join([text.rstrip("\n") or _LIST_HEADING, line]) + "\n"

    locked_read_modify_write(path, add, timeout=ARCHIVE_LOCK_TIMEOUT_S)
