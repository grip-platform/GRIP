"""Canonical file locking for GRIP.

Single implementation replacing 10+ independent locking patterns.
Uses LOCK_NB + polling for timeout safety (never blocks forever).

Usage:
    from file_lock import FileLock, LockTimeoutError

    # Exclusive lock (default)
    with FileLock("/path/to/file"):
        # ... write operations ...

    # Shared lock for readers
    with FileLock("/path/to/file", shared=True):
        # ... read operations ...

    # Sidecar lock (locks <path>.lock instead of data file)
    with FileLock("/path/to/data.json", sidecar=True):
        # ... overwrite data file safely ...

    # Convenience functions (backwards-compatible)
    locked_append("/path/to/file.jsonl", '{"key": "value"}')
    locked_write("/path/to/file.md", "full content")
    locked_read_modify_write("/path/to/file.md", lambda text: text + "one more line\\n")
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from _compat import fcntl


class LockTimeoutError(Exception):
    """Raised when file lock acquisition times out."""


class UnreadableFileError(OSError):
    """Raised when a file exists but cannot be read, so nothing was written to it.

    It is an OSError, so a caller that already reports a failed write reports this
    too. It is separate from a ``modify`` that returns None, which is a success
    with nothing to change (see :func:`locked_read_modify_write`).
    """


class FileLock:
    """Advisory file lock with mandatory timeout.

    Uses LOCK_NB + polling (10ms interval) for timeout safety.
    This avoids the blocking flock() that caused Gen 416 deadlocks.

    Args:
        path: File to lock. If sidecar=True, locks <path>.lock instead.
        timeout: Seconds to wait before raising LockTimeoutError.
        sidecar: Lock a separate .lock file alongside the data file.
                 Use for overwrite operations where the data file is replaced.
        shared: Use LOCK_SH instead of LOCK_EX (multiple readers allowed).
    """

    def __init__(
        self,
        path: str | Path,
        timeout: float = 5,
        sidecar: bool = False,
        shared: bool = False,
    ):
        self._path = Path(path)
        self._timeout = timeout
        self._sidecar = sidecar
        self._shared = shared
        self._fd = None

    @property
    def lock_path(self) -> Path:
        """The actual file being locked, resolved so the path names the file.

        Resolving does NOT change which file is locked. A symlinked alias
        (``~/.claude`` -> ``~/.grip``) already locked the same inode, because
        the OS follows the link at ``open()`` -- two spellings, one lock file,
        and they contend normally. What resolving fixes is the REPORT: the
        unresolved form made one lock file look like two in a debugger and in
        the LockTimeoutError message, which is actively misleading when the
        question being asked is "why did these two not contend?".

        ``locked_append`` below has always resolved; this makes the class
        agree with its own convenience functions.
        """
        base = self._path.resolve()
        if self._sidecar:
            return base.with_suffix(base.suffix + ".lock")
        return base

    def __enter__(self) -> "FileLock":
        lock_path = self.lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        mode = "r" if (self._shared and lock_path.exists()) else "a"
        self._fd = open(lock_path, mode)

        lock_op = fcntl.LOCK_SH if self._shared else fcntl.LOCK_EX
        start = time.monotonic()

        while True:
            try:
                fcntl.flock(self._fd.fileno(), lock_op | fcntl.LOCK_NB)
                return self  # Lock acquired
            except (BlockingIOError, OSError):
                elapsed = time.monotonic() - start
                if elapsed >= self._timeout:
                    self._fd.close()
                    self._fd = None
                    raise LockTimeoutError(
                        f"Could not acquire {'shared' if self._shared else 'exclusive'} "
                        f"lock on {lock_path} within {self._timeout}s"
                    )
                time.sleep(0.01)  # 10ms polling interval

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._fd:
            try:
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._fd.close()
            self._fd = None
        return False  # Don't suppress exceptions


# ── Convenience functions (backwards-compatible API) ──────────────


def _ends_inside_a_line(path: Path) -> bool:
    """True when the last line of ``path`` has no newline, so appended text would join it."""
    try:
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except OSError:  # the file is missing, or it is empty and has no last byte
        return False


def locked_append(filepath: str | Path, line: str, timeout: float = 5) -> None:
    """Append a line to a file with exclusive file lock.

    Drop-in replacement for the original locked_append.py.

    It holds the sidecar lock that :func:`locked_write` and
    :func:`locked_read_modify_write` hold, so an append and a rewrite of the same
    file wait for each other. Until 2026-12-04 it locked ``filepath`` itself, a
    lock no rewrite ever waited for, and a rewrite could discard the new line.

    The line is written as UTF-8 with an LF ending on every system, as
    ``locked_write`` writes. When the file's last line has no newline, one is
    added first: without it the new line joined the old one, and an index then
    showed one pointer where two had been written.

    Args:
        filepath: Path to file to append to.
        line: Line content to append (newline added if missing).
        timeout: Seconds to wait for lock before raising LockTimeoutError.
    """
    filepath = Path(filepath).resolve()
    filepath.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(filepath, timeout=timeout, sidecar=True):
        lead = "\n" if _ends_inside_a_line(filepath) else ""
        with open(filepath, "a", encoding="utf-8", newline="\n") as f:
            f.write(lead + (line if line.endswith("\n") else line + "\n"))
            f.flush()
            os.fsync(f.fileno())


def _atomic_replace(path: Path, content: str) -> None:
    """Write ``content`` into ``path`` via tempfile + ``os.replace`` (an atomic
    rename on POSIX and on Windows' ``os.replace``), so a reader never sees a
    half-written file. The caller must already hold the lock that serialises
    this against every other writer of ``path`` -- this function itself does
    no locking.

    The path is resolved first, as the lock's is. A link to the file therefore
    stays a link, and the file it names is the one replaced.

    The whole text reaches the temporary file or an OSError is raised. A bare
    ``os.write`` may stop early on a full disk and report only a byte count, and
    the short file would then replace the good one.
    """
    path = path.resolve()
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def locked_write(path: str | Path, content: str, timeout: float = 10) -> None:
    """Overwrite a file atomically while holding an exclusive lock.

    Uses sidecar lock + tempfile-rename for crash safety.

    Args:
        path: Target file path.
        content: Full replacement content.
        timeout: Seconds to wait for lock.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(path, timeout=timeout, sidecar=True):
        _atomic_replace(path, content)


def _current_text(
    path: Path, reader: Callable[[Path], str | None] | None, missing_text: str
) -> str:
    """The text ``modify`` is given, or UnreadableFileError when there is none to give."""
    try:
        text = reader(path) if reader else path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return missing_text
    except (OSError, UnicodeDecodeError) as exc:
        raise UnreadableFileError(f"{path} could not be read, so nothing was written to it: {exc}") from exc
    if text is None:
        raise UnreadableFileError(f"{path} could not be read, so nothing was written to it")
    return text


def locked_read_modify_write(
    path: str | Path,
    modify: Callable[[str], str | None],
    *,
    timeout: float = 10,
    missing_text: str = "",
    reader: Callable[[Path], str | None] | None = None,
) -> str | None:
    """Read ``path``, change its text and write it back as one locked step.

    A caller that reads a file and writes its result later leaves a window in
    which another writer can land a change that the earlier read never saw. The
    later write then discards that change. This function reads, changes and writes
    while it holds one lock, the sidecar lock that :func:`locked_write` and
    :func:`locked_append` take, so nothing can land in between. Every writer of a
    file that another process also writes must use one of these three.

    ``modify(current_text)`` returns the new text, or None when there is nothing
    to change. It runs while the lock is held, so it must do no slow I/O: no
    network call, no subprocess and no wait for a person. Every other writer of
    the file waits for it, and gives up after its own timeout. A small local
    write that has to land before this one is the one exception.

    Args:
        path: Target file path.
        modify: ``current_text -> new_text``, or None for no change.
        timeout: Seconds to wait for the lock.
        missing_text: The text ``modify`` is given when ``path`` does not exist.
        reader: Reads ``path`` in place of the default UTF-8 read. It returns
            None for a file that exists and cannot be read.

    Returns:
        The text written, or None when ``modify`` changed nothing.

    Raises:
        UnreadableFileError: ``path`` exists and could not be read. ``modify``
            was not called and nothing was written: an unreadable file must
            never be replaced by a blank one.
        LockTimeoutError: another writer held the lock for all of ``timeout``.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(path, timeout=timeout, sidecar=True):
        new_text = modify(_current_text(path, reader, missing_text))
        if new_text is not None:
            _atomic_replace(path, new_text)
        return new_text
