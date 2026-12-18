"""Keeping the Mac's storage within its limits without losing footage.

The local footage is capped at ``local_cap_gib`` (20 GiB) and must leave
``free_reserve_gib`` (10 GiB) free on the disk. When either limit is passed,
the oldest segments go first, **and only segments the VPS has receipted**: a
segment that has not reached the VPS is never deleted to make room, because
then a theft would take the only copy.

One exception keeps the camera running. If the disk falls below
``hard_floor_gib`` (2 GiB) free, the camera would stop and every new second
would be lost, so the oldest unreceipted footage goes too. That is reported as
an emergency, never done quietly.

``plan_purge`` decides and touches nothing; ``run`` measures, decides and
deletes. Transcripts, descriptions and events are kept a fixed number of days;
speech chunks a fixed number of hours.
"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib.cctv import segments as seg
from lib.cctv.config import GIB, Settings
from lib.cctv.upload import remote_name


@dataclass(frozen=True)
class Stored:
    """One local file of footage with its size: a segment, or a session's init.mp4."""

    session: str
    name: str
    size: int
    start_ms: int  # init.mp4 sorts just before its first segment

    @property
    def remote(self) -> str:
        return remote_name(self.session, self.name)


@dataclass
class Purge:
    delete: list[Stored] = field(default_factory=list)
    freed: int = 0
    emergency: bool = False
    warning: str | None = None


def _need(total: int, free: int, cap: int, reserve: int) -> int:
    return max(total - cap, reserve - free, 0)


def _take(purge: Purge, item: Stored) -> None:
    purge.delete.append(item)
    purge.freed += item.size


def _drop_inits_of_emptied_sessions(files: list[Stored], purge: Purge, live_session: str | None,
                                    receipted: set[str]) -> None:
    """A session's init.mp4 goes once all its segments go, if it is receipted too."""
    deleted = {(f.session, f.name) for f in purge.delete}
    remaining = {f.session for f in files if f.name != seg.INIT_NAME and (f.session, f.name) not in deleted}
    for f in files:
        if (f.name == seg.INIT_NAME and f.session not in remaining and f.session != live_session
                and (f.session, f.name) not in deleted and (f.remote in receipted or purge.emergency)):
            _take(purge, f)


def plan_purge(files: list[Stored], receipted: set[str], *, total: int, free: int, cap: int,
               reserve: int, hard_floor: int, live_session: str | None) -> Purge:
    """Which files to delete, oldest first. Pure: it measures nothing and deletes nothing."""
    purge = Purge()
    need = _need(total, free, cap, reserve)
    if need == 0:
        return purge
    ordered = sorted((f for f in files if f.name != seg.INIT_NAME), key=lambda f: f.start_ms)
    waiting = []
    for item in ordered:
        if purge.freed >= need:
            break
        if item.remote in receipted:
            _take(purge, item)
        else:
            waiting.append(item)
    short = need - purge.freed
    if short > 0:
        waiting_gib = sum(w.size for w in waiting) / GIB
        purge.warning = f"storage over its limit: {waiting_gib:.1f} GiB of footage is waiting for VPS receipts"
        if free + purge.freed < hard_floor:
            purge.emergency = True
            purge.warning = "EMERGENCY: disk nearly full, deleting footage the VPS has not receipted"
            for item in waiting:
                if free + purge.freed >= hard_floor:
                    break
                _take(purge, item)
    _drop_inits_of_emptied_sessions(files, purge, live_session, receipted)
    return purge


def stored_files(live: Path) -> list[Stored]:
    out: list[Stored] = []
    for session in seg.sessions(live):
        found = seg.session_segments(live, session)
        init = live / session / seg.INIT_NAME
        if init.exists():
            first = found[0].start_ms - 1 if found else 0
            out.append(Stored(session, seg.INIT_NAME, init.stat().st_size, first))
        out.extend(Stored(session, s.name, s.path(live).stat().st_size, s.start_ms) for s in found)
    return out


def expired_daily_files(folder: Path, days: int, now: float) -> list[Path]:
    """``YYYY-MM-DD.jsonl`` files older than ``days`` days (UTC dates)."""
    if not folder.is_dir():
        return []
    cutoff = (datetime.fromtimestamp(now, tz=timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    return sorted(p for p in folder.glob("????-??-??.jsonl") if p.stem < cutoff)


def expired_speech(folder: Path, hours: float, now: float) -> list[Path]:
    """Speech chunks whose start (``<start_ms>-<dur_ms>.wav``) is older than ``hours``."""
    if not folder.is_dir():
        return []
    cutoff_ms = int((now - hours * 3600) * 1000)
    out = []
    for wav in folder.glob("*/*.wav"):
        head = wav.stem.split("-", 1)[0]
        if head.isdigit() and int(head) < cutoff_ms:
            out.append(wav)
    return sorted(out)


def _remove_empty_session_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for folder in root.iterdir():
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def run(settings: Settings, receipted: set[str], now: float | None = None) -> Purge:
    """Measure, decide, delete. Returns the decision so the caller can alert on it."""
    now = time.time() if now is None else now
    paths, ret = settings.paths, settings.retention
    files = stored_files(paths.live)
    usage = shutil.disk_usage(paths.root)
    newest = seg.newest_segment(paths.live)
    purge = plan_purge(
        files, receipted, total=sum(f.size for f in files), free=usage.free,
        cap=int(ret.local_cap_gib * GIB), reserve=int(ret.free_reserve_gib * GIB),
        hard_floor=int(ret.hard_floor_gib * GIB), live_session=newest.session if newest else None,
    )
    for item in purge.delete:
        (paths.live / item.session / item.name).unlink(missing_ok=True)
    expired = (expired_daily_files(paths.transcripts, ret.transcripts_days, now)
               + expired_daily_files(paths.descriptions, ret.transcripts_days, now)
               + expired_daily_files(paths.events, ret.events_days, now)
               + expired_speech(paths.speech, ret.speech_keep_hours, now))
    for path in expired:
        path.unlink(missing_ok=True)
    _remove_empty_session_dirs(paths.live)
    _remove_empty_session_dirs(paths.speech)
    _prune_outbox(paths.state / "outbox", now)
    return purge


def _prune_outbox(outbox: Path, now: float, max_age_s: float = 86_400) -> None:
    """Ciphertext left behind by an emergency purge is removed after a day."""
    if not outbox.is_dir():
        return
    for item in outbox.glob("*.age"):
        if now - item.stat().st_mtime > max_age_s:
            os.unlink(item)
