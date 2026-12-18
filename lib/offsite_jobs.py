"""The launchd jobs of the off-machine backup (macOS): one for each set.

``bin/grip-offsite-backup install`` writes ``~/Library/LaunchAgents/com.grip.offsite-backup.<set>.plist`` from
``launchd/com.grip.offsite-backup.plist.template`` for every set in the settings, and loads it. ``uninstall`` removes
them all. Two facts of launchd shape the job:

- A job is started by the calendar (``StartCalendarInterval``), never by ``StartInterval``. launchd skips a
  ``StartInterval`` moment that falls in a sleep (on 5 December the hourly copy due at 00:10 UTC was missed that way),
  and runs a missed calendar moment once on waking.
- ``WatchPaths`` sees changes in a named folder, not in the folders below it. So every folder of a watched set is
  named, down to the last level that exists when ``install`` runs.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import offsite_settings as cfg  # noqa: E402
from claude_dir import get_claude_dir  # noqa: E402

LABEL_PREFIX = "com.grip.offsite-backup."
TEMPLATE = "com.grip.offsite-backup.plist.template"
MAX_WATCHED = 256  # launchd keeps one watch for each path; a deep tree is left to the schedule

Runner = Callable[..., subprocess.CompletedProcess]


def label(bset: cfg.BackupSet) -> str:
    return LABEL_PREFIX + bset.name


def agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def watch_paths(bset: cfg.BackupSet) -> list[str]:
    """Every source of a watched set, and every folder below each one. A missing optional source is named too."""
    if not bset.watch:
        return []
    found: list[str] = []
    for source in bset.sources:
        found.append(str(source.path))
        if source.path.is_dir():
            found.extend(str(p) for p in sorted(source.path.rglob("*")) if p.is_dir() and not p.is_symlink())
    return found[:MAX_WATCHED]


def render(bset: cfg.BackupSet, grip_dir: Path, home: Path) -> bytes:
    """The job for one set: the template with the set's name, schedule and watched folders put in."""
    template = (grip_dir / "launchd" / TEMPLATE).read_bytes()
    words = {"__SET__": bset.name, "__GRIP_DIR__": str(grip_dir), "__HOME__": str(home)}
    job = _fill(plistlib.loads(template), words)
    job["StartCalendarInterval"] = [{"Minute": minute} for minute in bset.schedule.minutes]
    watched = watch_paths(bset)
    if watched:
        job["WatchPaths"] = watched
    else:
        job.pop("WatchPaths", None)
    return plistlib.dumps(job)


def _fill(value, words: dict):
    if isinstance(value, str):
        for word, real in words.items():
            value = value.replace(word, real)
        return value
    if isinstance(value, list):
        return [_fill(v, words) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, words) for k, v in value.items()}
    return value


def _domain() -> Optional[str]:
    return f"gui/{os.getuid()}" if sys.platform == "darwin" else None


def install(runner: Runner = subprocess.run) -> int:
    """Write and load one job for each set, and remove the jobs of sets that are no longer named."""
    domain = _domain()
    if domain is None:
        print("Nothing to install here: the jobs run under launchd, and only macOS has launchd.", file=sys.stderr)
        return 2
    try:
        settings = cfg.load(to_copy=True)
    except cfg.SettingsError as exc:
        print(f"grip-offsite-backup: {exc}", file=sys.stderr)
        return 2
    agents_dir().mkdir(parents=True, exist_ok=True)
    (get_claude_dir() / "logs").mkdir(parents=True, exist_ok=True)
    wanted = {label(b) for b in settings.sets}
    for old in agents_dir().glob(f"{LABEL_PREFIX}*.plist"):
        if old.stem not in wanted:
            _unload(runner, domain, old)
    failed = [b.name for b in settings.sets if not _load(runner, domain, b)]
    for bset in settings.sets:
        print(f"{label(bset)}: every {bset.every}" + (f", and soon after a change in {len(watch_paths(bset))} watched "
                                                     "paths" if bset.watch else ""))
    return 1 if failed else 0


def _load(runner: Runner, domain: str, bset: cfg.BackupSet) -> bool:
    target = agents_dir() / f"{label(bset)}.plist"
    target.write_bytes(render(bset, get_claude_dir(), Path.home()))
    runner(["launchctl", "bootout", f"{domain}/{label(bset)}"], capture_output=True)
    done = runner(["launchctl", "bootstrap", domain, str(target)], capture_output=True, text=True)
    if done.returncode:
        print(f"{label(bset)}: launchctl bootstrap failed: {(done.stderr or '').strip()}", file=sys.stderr)
    return done.returncode == 0


def _unload(runner: Runner, domain: str, plist: Path) -> None:
    runner(["launchctl", "bootout", f"{domain}/{plist.stem}"], capture_output=True)
    plist.unlink(missing_ok=True)
    print(f"{plist.stem}: removed, its set is no longer named")


def uninstall(runner: Runner = subprocess.run) -> int:
    """Stop and remove every job. The copies, the keys and the records stay as they are."""
    domain = _domain()
    if domain is None:
        print("Nothing to uninstall here: the jobs run under launchd, and only macOS has launchd.", file=sys.stderr)
        return 2
    for plist in agents_dir().glob(f"{LABEL_PREFIX}*.plist"):
        _unload(runner, domain, plist)
    return 0


def main(command: str, runner: Runner = subprocess.run) -> int:
    return install(runner) if command == "install" else uninstall(runner)
