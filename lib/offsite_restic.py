"""Start restic for the off-machine backup, and keep only what may be shown.

``restic`` does the hard parts of ``bin/grip-offsite-backup``: it encrypts on this computer, sends only what is new,
goes on after a cut, and keeps every copy apart from the next. This module is the only place that starts it, so these
rules hold everywhere:

- No file name gets out. restic's JSON lines hold the operator's file names. :class:`Reader` keeps counts, sizes and
  times, and a plain message loses everything that looks like a path.
- A run that is cut off never needs a person. Every restic inherits the lock file this tool holds
  (:func:`held`), so a run that is gone is told from one that still works, and :func:`clear_dead_locks` removes only
  the locks of runs that are gone.
- Nothing is removed by accident. ``Restic.run`` refuses a command that can remove a copy unless its caller says
  ``removes=True``, and it never passes ``unlock --remove-all``.

It also reads and writes the few small files beside the repository (:class:`Shelf`), over ``ssh`` for an ``sftp:``
repository and directly for a folder on this computer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator, NamedTuple, Optional, Sequence

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from _compat import fcntl, windows_pid_alive  # noqa: E402

MIN_VERSION = (0, 18, 0)  # `check --json` and the size of every snapshot in `snapshots --json`
STALL_SECONDS = 30 * 60  # awake time without progress before a run is stopped
STALL_CHECK_S = 60  # how often a running restic is looked at for progress
OTHER_COMPUTER_LOCK_SECONDS = 12 * 3600  # a lock of another computer counts as dead after this long
RESTIC_STALE_SECONDS = 30 * 60  # restic's own `unlock` removes a lock that was not refreshed for this long
SSH_OPTIONS = (
    "-o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=6 "
    "-o ControlMaster=no -o ControlPath=none"
)
SAFE_COMMANDS = frozenset({"backup", "cat", "check", "find", "init", "list", "ls", "restore", "snapshots", "stats",
                           "unlock", "dump"})
REMOVING_COMMANDS = frozenset({"forget", "prune", "rewrite"})  # only lib/offsite_expire.py and the erase pass removes=True

NO_REPOSITORY, LOCKED, WRONG_KEY = 10, 11, 12  # restic's exit codes
COMPLETE, SOME_UNREADABLE = 0, 3


class ResticError(RuntimeError):
    """restic did not do what it was asked. ``code`` is its exit code."""

    def __init__(self, command: str, code: int, message: str = "") -> None:
        super().__init__(f"restic {command} ended with exit code {code}" + (f": {message}" if message else ""))
        self.command, self.code = command, code


class Busy(RuntimeError):
    """Another run of this tool holds the lock."""


class Entry(NamedTuple):
    """One thing in a snapshot or on the disk. ``micros`` is its time of last change in microseconds."""

    kind: str  # "file", "dir", "symlink" or another of restic's node types
    size: int
    micros: int


# ── Locks on this computer ────────────────────────────────────────────────


@contextmanager
def held(path: Path, *, shared: bool = False, wait_s: float = 0.0) -> Iterator[int]:
    """Hold a lock file and give its descriptor.

    Pass the descriptor to restic: the lock then lives as long as that restic does, even when this program is killed.
    Closing it here, and never unlocking it, is what keeps the lock with a restic that still runs.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _take(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX, wait_s)
        yield fd
    finally:
        os.close(fd)


def _take(fd: int, kind: int, wait_s: float) -> None:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, kind | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise Busy("another run of the backup is still going") from exc
        time.sleep(min(0.5, max(0.01, wait_s / 100)))


# ── Reading what restic prints ────────────────────────────────────────────


def without_paths(text: str) -> str:
    """A plain message, cut at the first thing that could be a path."""
    return re.sub(r"\S*[/\\]\S.*", "(path)", text.strip(), flags=re.S)[:200]


class Reader:
    """Follow restic's JSON lines and keep only counts, sizes and times."""

    def __init__(self, on_status: Optional[Callable[[dict], None]] = None) -> None:
        self.totals: dict = {}
        self.unreadable = 0
        self.message = ""
        self._on_status = on_status
        self._mark: object = None
        self._moved_at = time.monotonic()  # stands still while the computer sleeps, as it should

    def feed(self, raw: bytes) -> None:
        try:
            row = json.loads(raw)
            kind = row["message_type"]
        except (ValueError, KeyError, TypeError):
            self.message = without_paths(raw.decode("utf-8", "replace")) or self.message
            return
        handler = {"status": self._status, "summary": self._summary, "error": self._error, "exit_error": self._exit}.get(kind)
        if handler:
            handler(row)

    def _status(self, row: dict) -> None:
        mark = (row.get("files_done"), row.get("bytes_done"), row.get("total_files"), row.get("files_restored"))
        if mark != self._mark:
            self._mark, self._moved_at = mark, time.monotonic()
        if self._on_status:
            row.pop("current_files", None)
            self._on_status(row)

    def _summary(self, row: dict) -> None:
        self.totals = row

    def _error(self, _row: dict) -> None:
        self.unreadable += 1

    def _exit(self, row: dict) -> None:
        self.message = without_paths(str(row.get("message", "")))

    def moved(self) -> None:
        """Progress that is not a status line, such as the bytes of a file streamed back."""
        self._moved_at = time.monotonic()

    def stalled(self) -> bool:
        return time.monotonic() - self._moved_at > STALL_SECONDS


# ── restic itself ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Report:
    code: int
    totals: dict
    unreadable: int
    message: str


@dataclass(frozen=True)
class Restic:
    """One repository and the key file that opens it."""

    repository: str
    password_file: Path
    lock_fd: Optional[int] = None
    env: dict = field(default_factory=dict)

    def command(self, args: Sequence[str], *, removes: bool = False) -> list[str]:
        name = args[0]
        if name not in SAFE_COMMANDS and not (removes and name in REMOVING_COMMANDS):
            raise ValueError(f"restic {name} can remove a copy, and this caller did not say that it may")
        if "--remove-all" in args:
            raise ValueError("removing every lock could break a run that still works")
        options = ["-o", f"sftp.args={SSH_OPTIONS}"] if self.repository.startswith("sftp:") else []
        return [shutil.which("restic") or "restic", *options, *args]

    def environment(self) -> dict:
        mine = {"RESTIC_REPOSITORY": self.repository, "RESTIC_PASSWORD_FILE": str(self.password_file),
                "RESTIC_PROGRESS_FPS": "0.2"}
        kept = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_") or k == "RESTIC_CACHE_DIR"}
        return {**kept, **mine, **self.env}

    def _inherited(self) -> dict:
        if self.lock_fd is None or sys.platform == "win32":
            return {}
        return {"pass_fds": (self.lock_fd,)}

    def run(self, args: Sequence[str], *, cwd: Optional[Path] = None, removes: bool = False,
            on_status: Optional[Callable[[dict], None]] = None) -> Report:
        """Run a command that can take long. It is stopped when it makes no progress for half an hour awake."""
        child = subprocess.Popen(self.command(_with_json(args), removes=removes), cwd=cwd, env=self.environment(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 **self._inherited())
        reader = Reader(on_status)
        code = _follow(child, reader, child.stdout, reader.feed)
        return Report(code, reader.totals, reader.unreadable, reader.message)

    def digest(self, args: Sequence[str]) -> str:
        """The SHA-256 of what restic writes (``dump``), read a piece at a time. It holds the lock as ``run`` does, and
        it is stopped the same way when no byte arrives for half an hour awake."""
        child = subprocess.Popen(self.command(args), env=self.environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **self._inherited())
        reader, digest = Reader(), hashlib.sha256()

        def take(piece: bytes) -> None:
            digest.update(piece)
            reader.moved()
        code = _follow(child, reader, iter(lambda: child.stdout.read(1 << 20), b""), take)
        if code != COMPLETE:
            raise ResticError(args[0], code, reader.message)
        return digest.hexdigest()

    def lines(self, args: Sequence[str], *, removes: bool = False, as_json: bool = True) -> list:
        """The output of a command that answers with lines. Raises :class:`ResticError` when restic fails."""
        done = subprocess.run(self.command(_with_json(args) if as_json else args, removes=removes),
                              env=self.environment(), stdin=subprocess.DEVNULL, capture_output=True, **self._inherited())
        if done.returncode != COMPLETE:
            raise ResticError(args[0], done.returncode, _last_message(done.stderr))
        rows = [line for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        return [json.loads(row) for row in rows] if as_json else rows

    def snapshots(self, tag: Optional[str] = None) -> list[dict]:
        """Every snapshot, or those with a tag, oldest first."""
        rows = self.lines(["snapshots", "--no-lock", *(["--tag", tag] if tag else [])])
        return sorted(rows[0] if rows else [], key=lambda s: moment(s["time"]))

    def entries(self, snapshot: str) -> dict[str, Entry]:
        """Everything a snapshot holds, by path. The paths stay in memory."""
        rows = self.lines(["ls", "--no-lock", snapshot])
        return {r["path"]: Entry(r["type"], r.get("size", 0), int(moment(r["mtime"]) * 1_000_000 + 0.5))
                for r in rows if r.get("message_type") == "node"}


def _with_json(args: Sequence[str]) -> list[str]:
    """``--json`` straight after the command: after a ``--`` restic would take it for a path to copy."""
    return [args[0], "--json", *args[1:]]


def moment(text: str) -> float:
    """restic's time as seconds since 1970."""
    return datetime.fromisoformat(text).timestamp()


def _follow(child: subprocess.Popen, reader: Reader, pieces: Iterable[bytes], take: Callable[[bytes], None]) -> int:
    """Hand each piece restic writes to ``take``, end restic when it no longer moves, and give its exit code."""
    _keep_awake(child.pid)
    ended = threading.Event()
    threading.Thread(target=_stop_when_stalled, args=(child, reader, ended), daemon=True).start()
    try:
        for piece in pieces:
            take(piece)
    except BaseException:  # this program is being stopped, and restic must not go on without it
        child.terminate()
        raise
    finally:
        ended.set()
        code = child.wait()
    return code


def _stop_when_stalled(child: subprocess.Popen, reader: Reader, ended: threading.Event) -> None:
    """End a restic that no longer moves: the next run goes on from there, a stuck one never would."""
    while not ended.wait(STALL_CHECK_S):
        if reader.stalled():
            reader.message = f"no progress for {STALL_SECONDS // 60} minutes, so the run was stopped"
            child.terminate()
            return


def _keep_awake(pid: int) -> None:
    """Keep a Mac from falling asleep by itself while restic works. Closing the lid still puts it to sleep."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


def _last_message(stderr: bytes) -> str:
    reader = Reader()
    for line in stderr.splitlines():
        reader.feed(line)
    return reader.message


def missing_program() -> Optional[str]:
    """What has to be installed first, in a sentence, or None when both programs are there and new enough."""
    for name in ("restic", "age"):
        if shutil.which(name) is None:
            return f"'{name}' is not installed. Install it (on a Mac: brew install {name}) and try again."
    done = subprocess.run([shutil.which("restic"), "version"], capture_output=True, text=True)
    found = re.search(r"restic (\d+)\.(\d+)\.(\d+)", done.stdout)
    if not found or tuple(int(n) for n in found.groups()) < MIN_VERSION:
        return f"restic {'.'.join(map(str, MIN_VERSION))} or newer is needed. Update it (on a Mac: brew upgrade restic)."
    return None


# ── Locks in the repository ───────────────────────────────────────────────


def _restic_runs(pid: int) -> bool:
    """Is there a live restic with this process number? Another program can have got the number since."""
    if sys.platform == "win32":
        return windows_pid_alive(pid)
    done = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True)
    return "restic" in done.stdout


def _is_dead(lock: dict, now: float) -> bool:
    """True when the run that made this lock is certainly gone."""
    if lock.get("hostname") == socket.gethostname():
        return not _restic_runs(int(lock.get("pid", 0)))
    return now - moment(lock["time"]) > OTHER_COMPUTER_LOCK_SECONDS


def clear_dead_locks(restic: Restic, now: Optional[float] = None) -> int:
    """Remove the locks of runs that are gone, and return how many there were.

    Call it only while holding this tool's own lock file alone, so no run of this computer is live. restic's `unlock`
    then removes the locks whose process is gone here, and any lock that was not refreshed for 30 minutes. The second
    rule is not enough by itself: a run on a computer that slept for an hour is still live. So `unlock` is left for
    the next time while any lock it would remove is not certainly dead.
    """
    now = time.time() if now is None else now
    ids = restic.lines(["list", "locks", "--no-lock"], as_json=False)
    locks = [json.loads("\n".join(restic.lines(["cat", "lock", i, "--no-lock"], as_json=False))) for i in ids]
    dead = [lock for lock in locks if _is_dead(lock, now)]
    doubtful = [lock for lock in locks if lock not in dead and now - moment(lock["time"]) > RESTIC_STALE_SECONDS]
    if not dead or doubtful:
        return 0
    restic.lines(["unlock"], as_json=False)
    return len(dead)


# ── The folder beside the repository ──────────────────────────────────────


@dataclass(frozen=True)
class Shelf:
    """The folder that holds the repository, as the vault on the server sees it: the delivery folder.

    The key for another computer and the steps to use it are kept here, and the signed lists in ``signed/``. A file here
    never changes its content: a new version gets a new name, with its digest in it.
    """

    host: Optional[str]  # None for a folder on this computer
    folder: str

    @classmethod
    def beside(cls, repository: str) -> "Shelf":
        if repository.startswith("sftp:"):
            _, host, path = repository.split(":", 2)
            return cls(host, path.rstrip("/").rpartition("/")[0] or ".")
        return cls(None, str(Path(repository).parent))

    def _ssh(self, command: str, data: bytes = b"") -> bytes:
        argv = ["ssh", *shlex.split(SSH_OPTIONS), str(self.host), command]
        done = subprocess.run(argv, input=data, capture_output=True, timeout=600)
        if done.returncode:
            raise ResticError("ssh", done.returncode, without_paths(done.stderr.decode("utf-8", "replace")))
        return done.stdout

    def _here(self, name: str) -> Path:
        return Path(self.folder) / name

    def read(self, name: str) -> Optional[bytes]:
        """A file's content, or None when it is not there."""
        if self.host is None:
            return self._here(name).read_bytes() if self._here(name).exists() else None
        quoted = shlex.quote(f"{self.folder}/{name}")
        got = self._ssh(f"if [ -e {quoted} ]; then printf +; cat -- {quoted}; else printf -- -; fi")
        return got[1:] if got[:1] == b"+" else None

    def files(self) -> dict[str, int]:
        """Every file below the folder, as its path from there and its size."""
        if self.host is None:
            top = Path(self.folder)
            return {p.relative_to(top).as_posix(): p.stat().st_size for p in top.rglob("*") if p.is_file()}
        # NUL between fields: a file name can hold a tab or a line break, never a NUL. GNU find, as on Linux servers.
        fields = self._ssh(f"cd -- {shlex.quote(self.folder)} && find . -type f -printf '%P\\0%s\\0'").split(b"\0")
        return {name.decode("utf-8", "replace"): int(size) for name, size in zip(fields[0::2], fields[1::2]) if name}

    def put(self, name: str, data: bytes) -> None:
        """Write a new file, readable by its owner alone, under a name that begins with a dot, then move it into place.
        A file of that name that is already there is left as it is: its name says what it holds. The half-written
        file never stays behind."""
        folder, final = PurePosixPath(name).parent, PurePosixPath(name).name
        if self.host is None:
            target = self._here(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            half = target.parent / f".{final}"
            try:
                half.write_bytes(data)
                os.chmod(half, 0o600)
                if not target.exists():
                    os.rename(half, target)
            finally:
                half.unlink(missing_ok=True)
            return
        where, half, target = shlex.quote(f"{self.folder}/{folder}"), shlex.quote("." + final), shlex.quote(final)
        self._ssh(f"umask 077; mkdir -p -- {where} && cd -- {where} && {{ cat > {half} && "
                  f"{{ [ -e {target} ] || mv -- {half} {target}; }}; s=$?; rm -f -- {half}; exit $s; }}", data)

    def remove(self, names: Sequence[str]) -> None:
        """Remove files this tool wrote here before, such as an older signed list. Never a file of the repository."""
        if any(n.split("/", 1)[0] != "signed" and not n.startswith("recovery-key-") for n in names):
            raise ValueError("only the signed lists and older recovery keys are removed here")
        if not names:
            return
        if self.host is None:
            for name in names:
                self._here(name).unlink(missing_ok=True)
            return
        self._ssh(f"cd -- {shlex.quote(self.folder)} && rm -f -- " + " ".join(shlex.quote(n) for n in names))
