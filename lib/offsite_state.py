"""What the off-machine backup's modules share: its state folder, its clocks, its one alarm error, and one pattern rule.

The state folder is ``state/offsite-backup/`` in the GRIP folder (never committed): one record for each set, the
repository's record, the list of snapshots this computer made, and copies of the lists it signed. Every file there is
private to this user.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from claude_dir import get_claude_dir  # noqa: E402
from file_lock import FileLock  # noqa: E402


class Damaged(RuntimeError):
    """A copy on the server is missing, replaced or not what was sent. This never waits for the offline grace."""


def say(text: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()), text, flush=True)


def wall() -> float:
    return time.time()


def awake() -> float:
    """Seconds since the computer started, not counting sleep (macOS and Linux). After a restart it begins at zero."""
    return time.monotonic()


def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(wall()))


def state_dir() -> Path:
    return get_claude_dir() / "state" / "offsite-backup"


def read_json(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(file: Path, data: dict) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(file.parent, 0o700)
    temporary = file.with_name(file.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, file)


def repository_record() -> Path:
    return state_dir() / "repository.json"


def repository_lock() -> Path:
    """The lock file every run of this tool holds while it uses the repository: shared to copy, alone to change it."""
    return state_dir() / "repository.lock"


@contextmanager
def changing_repository_record() -> Iterator[dict]:
    """Read the repository's record for a change, and write back only what was changed, under a lock of its own.

    A scheduled run and a command by hand can each hold the record for minutes. Writing back the whole of an old copy
    would undo what the other wrote meanwhile, so only the keys this caller set or removed are written. They are
    written even when the caller stops with an error: a check that was done stays done."""
    record = read_json(repository_record())
    before = copy.deepcopy(record)
    try:
        yield record
    finally:
        changed = {key: value for key, value in record.items() if before.get(key) != value}
        removed = [key for key in before if key not in record]
        if changed or removed:
            state_dir().mkdir(parents=True, exist_ok=True)
            with FileLock(repository_record(), timeout=60, sidecar=True):
                current = {**read_json(repository_record()), **changed}
                for key in removed:
                    current.pop(key, None)
                write_json(repository_record(), current)


def glob_escape(path: str) -> str:
    """A restic pattern that matches this one path, for a command line (``restic find``): every character restic's
    matcher would read as a wildcard is escaped. The path is absolute, so it can never begin with ``!``, which restic
    reads at the start of a pattern as "except"; inside a name ``!`` is an ordinary character there."""
    if not path.startswith("/"):
        raise ValueError("a pattern for one path must be the absolute path inside the snapshot")
    return re.sub(r"([\\*?\[\]])", r"\\\1", path)


def splits_a_pattern_line(path: str) -> bool:
    """Whether a path holds a line break. restic reads a pattern file line by line, so no line can name such a path,
    and the part after the break would become a pattern of its own, which matches anywhere. A carriage return or a
    space at the end of a path is fine: pattern_line keeps it inside brackets."""
    return "\n" in path


def pattern_line(path: str) -> str:
    """The same as a line of a pattern file (``--include-file``, ``--exclude-file``): restic also trims the line and
    replaces ``$NAME`` with a variable, so ``$`` is doubled and a space at the end is kept inside brackets."""
    if splits_a_pattern_line(path):
        raise ValueError("a line of a pattern file cannot name a path that holds a line break")
    text = glob_escape(path).replace("$", "$$")
    return text if not text[-1].isspace() else f"{text[:-1]}[{text[-1]}]"
