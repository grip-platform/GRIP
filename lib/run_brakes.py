"""A /connect run's brakes as the thread making a call sees them, and a spawn that obeys them.

/connect's meter refuses every call once a team run must stop (GRIP#10685). A call already
sent ran on: a subscription seat (``claude -p``, ``codex exec``) kept going until its own
timeout, up to 900 seconds (GRIP#10770, item 1). So the meter applies the run's stop check to
its own thread for the length of each call it makes (:func:`applied`). The council's spawn
checks :func:`active` and, inside such a call, starts the seat with :func:`run`, which polls
the check every :data:`POLL_S` seconds. Once the run must stop, the seat's whole process group
is ended and the call raises :class:`Stopped`: within POLL_S seconds of the stop, plus up to
five more for a seat that ignores SIGTERM before SIGKILL ends it.

Outside a metered call nothing is applied, :func:`active` is false, and every spawn runs as
it always has. An HTTP call is not a process that can be ended: it runs to its read timeout.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator

# One module under both import names, so Stopped is one class whichever name imports it.
# lib/sovereign_council.py imports it as run_brakes, /connect as lib.run_brakes.
for _name in ("run_brakes", "lib.run_brakes"):
    sys.modules.setdefault(_name, sys.modules[__name__])

#: Seconds between two looks at the brakes while a seat runs, as often as v1's supervisor looks.
POLL_S = 5.0
#: Seconds a process group gets to end after SIGTERM before what is left of it gets SIGKILL.
GRACE_S = 5.0

_LOCAL = threading.local()


class Stopped(BaseException):
    """A stop marker or a room veto ended the run (GRIP#10685), so the call was never sent,
    or the seat it started was ended (GRIP#10770).

    It derives from BaseException, as asyncio.CancelledError does. The meeting and the coders
    survive a dead seat by catching Exception and trying its next rung. A stop must pass those
    handlers, so the meeting or the coder ends at its next call instead of trying every rung
    that is left."""


@contextlib.contextmanager
def applied(stop_reason: Callable[[], str]) -> Iterator[None]:
    """Apply a run's stop check to this thread until the block ends. A nested block adds its
    check to the ones outside it and never hides them: any check that says stop wins."""
    outer = getattr(_LOCAL, "checks", ())
    _LOCAL.checks = outer + (stop_reason,)
    try:
        yield
    finally:
        _LOCAL.checks = outer


def active() -> bool:
    """Whether a run's brakes are applied to this thread."""
    return bool(getattr(_LOCAL, "checks", ()))


def reason() -> str:
    """Why this thread's run must stop, the outermost check that says so first, or "" when
    none does or no brakes are applied."""
    for check in getattr(_LOCAL, "checks", ()):
        why = check()
        if why:
            return why
    return ""


def kill_group(proc: subprocess.Popen) -> None:
    """End the process group this process started for ``proc``, by its id, never a name
    match: SIGTERM, then SIGKILL to whatever of the group is left after :data:`GRACE_S`
    seconds. The group is checked, not only its leader, because the leader may have exited
    while a child it started still runs (Codex on GRIP#10816). Moved here from
    lib/connect_check.py, the v1 conductor's supervisor, which still uses it."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return  # nothing of the group is left that a signal can reach
        if _group_ended(proc, GRACE_S):
            return


def _group_ended(proc: subprocess.Popen, within: float) -> bool:
    """Whether no live process of ``proc``'s group is left within ``within`` seconds. The
    leader is reaped as soon as it exits, so it never counts as left over. macOS answers a
    group holding only zombies with EPERM where Linux answers ESRCH, so both mean ended."""
    end = time.monotonic() + within
    while True:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def run(argv: list, *, input: str, env: dict, timeout: float) -> subprocess.CompletedProcess:
    """``subprocess.run`` with ``input`` sent and UTF-8 text captured, as the council runs a
    seat, but in its own process group and looking at this thread's brakes every
    :data:`POLL_S` seconds. A stop ends the group and raises :class:`Stopped`. A timeout ends
    the group and raises ``subprocess.TimeoutExpired``.

    The seat reads its prompt from an unnamed temporary file, as v1's coder reads its own,
    never from a pipe. On Python 3.12 (measured), ``communicate`` stops writing its input
    after its first timeout, so a prompt larger than a pipe's buffer, sent to a seat that is
    slow to start reading, would never arrive whole and the seat would wait to its timeout."""
    with tempfile.TemporaryFile() as prompt:
        prompt.write(input.encode("utf-8"))
        prompt.seek(0)
        proc = subprocess.Popen(argv, stdin=prompt, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", env=env, start_new_session=True)
    deadline = time.monotonic() + timeout
    finished = False
    try:
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                out, err = proc.communicate(timeout=_until_next_look(deadline))
                finished = True
                return subprocess.CompletedProcess(argv, proc.returncode, out, err)
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            why = reason()
            if why:
                raise Stopped(f"{why}; the seat's process was ended")
    finally:
        if not finished:  # stopped, timed out or interrupted: end the group, its leader or not
            kill_group(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=5)  # close the ended seat's pipes


def _until_next_look(deadline: float) -> float:
    return max(0.01, min(POLL_S, deadline - time.monotonic()))
