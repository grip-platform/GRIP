"""Forward HAL's warnings to the operator through GRIP's /notify backends.

Why this exists. When HAL's account switch stops switching, or withholds a
stop, it "tells the operator once" by writing a notice into
``$HAL_HOME/state/hal/notifications/history.json`` through its notification
hub. Nothing read that file. On 2026-12-14 a search of the GRIP and HAL trees
found no reader, so the stops of 9 and 12 December reached no one, and
switching stayed off until someone noticed another way.

Each run reads that history and sends every warning, error or critical notice
it has not sent before, oldest first, through ``lib.grip_notify``'s configured
backends (macOS local, iMessage, Slack). A notice counts as sent only when at
least one backend delivered it. So a run during an outage sends it again next
time, and a failure stops the run so the order holds. The first run never
replays old notices one by one: it sends one summary of the backlog, then
forwards only what is new.

What it remembers. The forwarder keeps the identity of each notice it sent
(event, timestamp and message), the newest ``SEEN_LIMIT`` of them, in
``$CLAUDE_DIR/state/hal-notices/forwarded.json``. That file is its only state,
and HAL never reads it. Remembering identities rather than one high-water
timestamp means two notices with the same timestamp, a notice with none, and
an older notice saved late are all still sent. Only one run works at a time:
a second run skips while another holds the lock beside that file. If the record
cannot be read, the next run sends one summary that says so, never a replay,
and starts a fresh record.

Run it with ``bin/grip-hal-notices`` (``--dry-run`` sends and records
nothing). It exits 1 while something due was not delivered, so
``launchctl list com.grip.hal-notices`` shows delivery trouble.
``config/launchd/com.grip.hal-notices.plist.template`` runs it every five
minutes.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

from lib.grip_notify import Notification, default_notifier

try:
    import fcntl
except ImportError:  # Windows: no lock, so two runs at one instant may both send
    fcntl = None

FORWARDED = ("warning", "error", "critical")
URGENT = ("error", "critical")
SEEN_LIMIT = 1000
TITLES = {
    "account_switch.stopped": "HAL: account switching stopped",
    "account_switch.withheld": "HAL: a switching stop was withheld",
    "wire_release.attention": "HAL: a wire needs attention",
}


class Busy(RuntimeError):
    """Another run holds the forwarder's lock."""


def hal_history_path(env: Mapping[str, str] = os.environ) -> Path:
    """HAL's notification history: ``$HAL_HOME/state/hal/notifications/history.json``."""
    home = env.get("HAL_HOME") or str(Path.home() / ".hal")
    return Path(home) / "state" / "hal" / "notifications" / "history.json"


def state_path(claude_dir: Path) -> Path:
    return Path(claude_dir) / "state" / "hal-notices" / "forwarded.json"


def read_history(path: Path) -> list:
    """Every notice in the history that is an object; a missing or damaged file is none."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in data if isinstance(n, dict)] if isinstance(data, list) else []


def _ts(notice: Mapping[str, Any]) -> float:
    value = notice.get("timestamp")
    return float(value) if isinstance(value, (int, float)) else 0.0


def identity(notice: Mapping[str, Any]) -> str:
    """What makes a notice this notice: its event, its timestamp and its message."""
    return json.dumps([notice.get("event"), notice.get("timestamp"), notice.get("message")])


def forwardable(history: Iterable[Mapping[str, Any]]) -> list:
    """Warning, error and critical notices, oldest first; one with no time comes first."""
    return sorted((n for n in history if n.get("severity") in FORWARDED), key=_ts)


def as_notification(notice: Mapping[str, Any]) -> Notification:
    event = str(notice.get("event") or "a notice")
    return Notification(title=TITLES.get(event, f"HAL: {event}"),
                        body=str(notice.get("message", "")),
                        priority="high" if notice.get("severity") in URGENT else "normal")


def backlog_summary(notices: list, *, unreadable: bool = False) -> Notification:
    """One message for the notices that piled up before the first run, never a replay.

    When the forwarder's own record was unreadable it cannot tell which of them
    already reached the operator, so the message says so instead of claiming
    that none did."""
    newest = notices[-1].get("message", "")
    if unreadable:
        return Notification(
            title=f"HAL: {len(notices)} notices summarised (forwarder record unreadable)",
            body=(f"The HAL notice forwarder could not read its record of what it sent, so it "
                  f"sends one summary of HAL's {len(notices)} warnings instead of repeating "
                  f"them. Some may have reached you before. The newest: {newest}"),
            priority="normal")
    return Notification(
        title=f"HAL: {len(notices)} earlier notices never reached you",
        body=(f"HAL's notice file held {len(notices)} warnings that nothing forwarded "
              f"until now. The newest: {newest}"),
        priority="normal")


def _delivered(results: Optional[Iterable[Any]]) -> bool:
    return any(getattr(result, "ok", False) for result in results or [])


def _load_seen(state: Path) -> Optional[list]:
    """The identities already sent; None before the first run or when unreadable."""
    try:
        seen = json.loads(Path(state).read_text(encoding="utf-8"))["seen"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return [key for key in seen if isinstance(key, str)] if isinstance(seen, list) else None


def _save_seen(state: Path, seen: list) -> None:
    state = Path(state)
    state.parent.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=state.parent, prefix=".forwarded-", suffix=".json")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump({"seen": seen[-SEEN_LIMIT:], "saved_at": time.time()}, out)
    os.replace(partial, state)


@contextlib.contextmanager
def one_run_at_a_time(state: Path) -> Iterator[None]:
    """Hold the forwarder's lock for the block, or raise Busy at once."""
    lock = Path(state).with_name(Path(state).name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy(f"another run holds {lock}") from None
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _first_run(notices: list, state: Path, notifier: Any, dry_run: bool,
               unreadable: bool = False) -> dict:
    if dry_run:
        return {"first_run": True, "would_send": 1 if notices else 0, "sent": 0}
    summary = backlog_summary(notices, unreadable=unreadable) if notices else None
    if summary is not None and not _delivered(notifier.send(summary)):
        return {"first_run": True, "sent": 0, "delivered": False}
    _save_seen(state, [identity(n) for n in notices])
    return {"first_run": True, "sent": 1 if notices else 0, "backlog": len(notices)}


def _due(notices: list, seen: list) -> list:
    """Notices not sent before, each identity once, even when the file repeats one."""
    known, due = set(seen), []
    for notice in notices:
        key = identity(notice)
        if key not in known:
            known.add(key)
            due.append(notice)
    return due


def _forward_new(notices: list, seen: list, state: Path, notifier: Any, dry_run: bool) -> dict:
    due = _due(notices, seen)
    if dry_run:
        return {"would_send": len(due), "sent": 0}
    sent = 0
    for notice in due:
        if not _delivered(notifier.send(as_notification(notice))):
            break
        seen.append(identity(notice))
        _save_seen(state, seen)
        sent += 1
    return {"due": len(due), "sent": sent}


def forward(*, history_path: Path, state_path: Path, notifier: Any,
            dry_run: bool = False) -> dict:
    """One run: send what has not been sent, oldest first, and remember each delivery.

    A dry run takes no lock and writes nothing: state is only ever replaced
    atomically, so reading it without the lock is safe."""
    if dry_run:
        return _run(history_path, state_path, notifier, dry_run=True)
    try:
        with one_run_at_a_time(state_path):
            return _run(history_path, state_path, notifier, dry_run=False)
    except Busy as exc:
        return {"skipped": str(exc), "sent": 0}


def _run(history_path: Path, state_path: Path, notifier: Any, *, dry_run: bool) -> dict:
    notices = forwardable(read_history(history_path))
    seen = _load_seen(state_path)
    if seen is None:
        return _first_run(notices, state_path, notifier, dry_run,
                          unreadable=Path(state_path).exists())
    return _forward_new(notices, seen, state_path, notifier, dry_run)


def exit_code(result: Mapping[str, Any]) -> int:
    """1 while something due was not delivered, so launchd's last exit status shows it."""
    if result.get("delivered") is False:
        return 1
    return 1 if result.get("due", 0) > result.get("sent", 0) else 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="grip-hal-notices",
        description="Forward HAL's warnings to the operator through GRIP's /notify backends.")
    parser.add_argument("--dry-run", action="store_true",
                        help="say what would be sent; send and record nothing")
    args = parser.parse_args(argv)
    claude_dir = Path(os.environ.get("CLAUDE_DIR") or Path.home() / ".claude")
    result = forward(history_path=hal_history_path(), state_path=state_path(claude_dir),
                     notifier=default_notifier(), dry_run=args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
