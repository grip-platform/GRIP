"""Keep 23 days of copies, then let them go: the backup machine's half of "deleted files are kept for 30 days".

The other 7 days are the vault's (``docs/offsite-vault.md``). Once a day, and only after a good backup and a passed
``restic check`` in the same run, each set's snapshots older than ``keep_days`` (counted from the set's newest
snapshot, so nothing expires while no backup runs) are forgotten, and ``prune --max-unused 0`` takes their data out
of the repository's files.

Nothing is pruned while a set looks damaged or emptied, because a prune makes a deletion final 23 days later:

- the set's newest snapshot is missing, or has fewer than nine tenths of the files or bytes of the one before it;
- since the last clean-up, more than 1% of a set's files or more than 500 MB have gone.

Then the clean-up waits, and ``status`` raises the alarm until V>> runs ``bin/grip-offsite-backup accept SET``.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from offsite_restic import COMPLETE, Restic, ResticError  # noqa: E402

GONE_SHARE = 0.01  # more than this share of a set's files gone since the last clean-up holds it
GONE_BYTES = 500 * 10**6
#: A copy with fewer files or bytes than this share of the one before is in doubt. The shrink alarm, this clean-up's
#: hold and restore's choice all use it, so a hold never comes without the alarm that offers accept.
NEWEST_SHARE = 0.9
EVERY_S = 20 * 3600


@dataclass
class Outcome:
    held: list = field(default_factory=list)  # why the clean-up waits, one line for each set
    forgotten: list = field(default_factory=list)  # snapshot IDs that are gone now
    pruned: bool = False


def _totals(snapshot: dict) -> tuple[int, int]:
    summary = snapshot.get("summary") or {}
    return summary.get("total_files_processed", 0), summary.get("total_bytes_processed", 0)


def newest_doubt(name: str, snapshots: list[dict], accepted: Optional[str] = None) -> Optional[str]:
    """Why the set's newest snapshot cannot be trusted for a clean-up, or None. ``accepted`` is a snapshot V>> said is
    small on purpose."""
    if not snapshots:
        return f"{name}: there is no snapshot of this set"
    if len(snapshots) == 1 or snapshots[-1]["id"] == accepted:
        return None
    (files, size), (files_before, size_before) = _totals(snapshots[-1]), _totals(snapshots[-2])
    if files < NEWEST_SHARE * files_before or size < NEWEST_SHARE * size_before:
        return (f"{name}: the newest snapshot holds {files} files and {size} bytes; the one before held "
                f"{files_before} files and {size_before} bytes")
    return None


def gone_doubt(name: str, now: dict, baseline: Optional[dict]) -> Optional[str]:
    """Why too much of the set has gone since the last clean-up, or None. ``now`` and ``baseline`` are totals."""
    if not baseline:
        return None
    gone_files = baseline["files"] - now["files"]
    gone_bytes = baseline["bytes"] - now["bytes"]
    if gone_files > GONE_SHARE * baseline["files"] or gone_bytes > GONE_BYTES:
        return (f"{name}: {max(gone_files, 0)} files and {max(gone_bytes, 0)} bytes have gone since the last "
                "clean-up")
    return None


def doubts(restic: Restic, sets_now: dict, record: dict) -> list[str]:
    """Every reason not to prune today. ``sets_now`` maps each set to its totals in its newest proved snapshot."""
    found, baselines, accepted = [], record.get("baselines") or {}, record.get("accepted") or {}
    for name, now in sets_now.items():
        newest = newest_doubt(name, restic.snapshots(name), accepted.get(name))
        found += [d for d in (newest, gone_doubt(name, now, baselines.get(name))) if d]
    return found


def _removed(groups: list) -> list[str]:
    return [snapshot["id"] for group in (groups[0] if groups else []) for snapshot in group.get("remove") or []]


def forget(restic: Restic, name: str, keep_days: float, leaving: Callable[[list], None] = lambda ids: None,
           host: Optional[str] = None) -> list[str]:
    """Forget the set's snapshots older than ``keep_days`` before its newest one. The IDs that went. ``leaving`` is
    told which will go before any goes (a dry run), so a run cut off half way is never taken for damage. ``host``
    keeps it to this computer's own snapshots, so another computer's never vanish under it."""
    policy = ["--tag", name, *(["--host", host] if host else []), "--group-by", "host",
              "--keep-within", f"{int(keep_days)}d"]
    leaving(_removed(restic.lines(["forget", "--dry-run", *policy], removes=True)))
    return _removed(restic.lines(["forget", *policy], removes=True))


def prune(restic: Restic) -> None:
    """Take the data of forgotten snapshots out of the repository's files, down to the last unused byte."""
    report = restic.run(["prune", "--max-unused", "0"], removes=True)
    if report.code != COMPLETE:
        raise ResticError("prune", report.code, report.message)


def clean_up(restic: Restic, sets_now: dict, record: dict, keep_days: float, now: Optional[float] = None,
             leaving: Callable[[list], None] = lambda ids: None, host: Optional[str] = None) -> Outcome:
    """Once a day: forget and prune, unless a doubt holds it. ``record`` is the repository's record, changed here.
    ``leaving`` is told each snapshot that is about to be forgotten, before it is; only ``host``'s are."""
    now = time.time() if now is None else now
    if now - record.get("cleaned_at", 0) < EVERY_S:
        return Outcome()
    held = doubts(restic, sets_now, record)
    if held:
        record["clean_up_held"] = held
        return Outcome(held=held)
    outcome = Outcome(forgotten=[i for name in sets_now for i in forget(restic, name, keep_days, leaving, host)])
    prune(restic)
    outcome.pruned = True
    record.update(cleaned_at=now, baselines={k: dict(v) for k, v in sets_now.items()})
    record.pop("clean_up_held", None)
    record.pop("clean_up_due", None)
    return outcome


def accept(record: dict, name: str, totals: dict, snapshot: str) -> None:
    """V>> has looked: what has gone from this set went on purpose, so the clean-up may go on from here."""
    record.setdefault("baselines", {})[name] = dict(totals)
    record.setdefault("accepted", {})[name] = snapshot
    record.pop("clean_up_held", None)
    record.update(cleaned_at=0, clean_up_due=True)  # the next run goes on with it


def describe(outcome: Outcome) -> str:
    if outcome.held:
        return "the clean-up waits: " + "; ".join(outcome.held)
    if outcome.pruned:
        return f"cleaned up: {len(outcome.forgotten)} snapshots older than the time kept were forgotten and pruned"
    return ""


def dumps(outcome: Outcome) -> str:
    return json.dumps({"held": outcome.held, "forgotten": len(outcome.forgotten), "pruned": outcome.pruned})
