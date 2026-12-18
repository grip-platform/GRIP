#!/usr/bin/env python3
"""
Atomic write pattern for crash-resistant file operations.
Adapted from Cortex by Tomas Hjertefolger (MIT License).
https://github.com/hjertefolger/cortex

The writer gives no locking. With two writers the later replace wins, on every
platform, so a caller that reads, changes and writes a shared file needs a lock
of its own. Measured on 2026-12-08 with no lock: two processes lost 200 of 400
writes, and each of those writes had reported success.

``read_text_with_new_tries`` and ``read_bytes_with_new_tries`` read a file that
this writer may replace at the same instant. Use them for every file that one
process reads with no lock while another replaces it through this writer. The
two harness ledgers and settings.json are read so.

``replace_with_new_tries`` is the last step of the writer by itself, for a module
that prepares its temporary file in its own way: lib/settings_merge.py and
lib/tree_sync_resolve.py, which keep the file's permission bits.
"""

import os
import tempfile
import time
from pathlib import Path

# Seconds to wait before each new try of a replace that Windows refused.
#
# Windows refuses os.replace while any other process has the target or the
# temporary file open, whatever that process opened it for. Measured on
# 2026-12-08 with Python 3.13.3 on Windows 11: PermissionError with WinError 5
# for an open target and WinError 32 for an open temporary file. The other
# process is a reader or a second writer and is done within milliseconds, so a
# write that gave up at the first refusal was lost for no lasting reason.
# Git's Windows layer meets the same refusal and waits these five steps
# (compat/mingw.c, retry_ask_yes_no): it gives up its time slice first, then
# sleeps a little longer each time. Together they are 71 ms. The reader below
# waits the same five steps after a read that Windows refused.
_PAUSES_AFTER_A_REFUSED_REPLACE = (0.0, 0.001, 0.010, 0.020, 0.040)

# What Windows answers when another process has a file of the replace open:
# ERROR_ACCESS_DENIED and ERROR_SHARING_VIOLATION.
_OPEN_IN_ANOTHER_PROCESS = (5, 32)

# True on Windows. A module constant, so a test can run both rules on any platform.
_ON_WINDOWS = os.name == "nt"


def _refused_for_an_open_file(error: OSError) -> bool:
    """True for the refusal that Windows gives while another process has a file open."""
    try:
        return error.winerror in _OPEN_IN_ANOTHER_PROCESS
    except AttributeError:  # on a Mac and on Linux an OSError has no winerror
        return False


def replace_with_new_tries(temp_path: str, path: Path) -> None:
    """Move the temporary file over the target, with new tries for an open file.

    Only the refusal that Windows gives for an open file is tried again. Every
    other error is raised at once, and so is every error on a Mac and on Linux.
    After the last pause comes one plain try, so a file that stays locked, such
    as a read-only target, fails as it did before.
    """
    for pause in _PAUSES_AFTER_A_REFUSED_REPLACE:
        try:
            os.replace(temp_path, path)
            return
        except PermissionError as error:
            if not _refused_for_an_open_file(error):
                raise
            time.sleep(pause)
    os.replace(temp_path, path)


def _read_with_new_tries(read):
    """What ``read()`` returns, with new tries for a read that Windows refuses.

    Windows refuses a read while another process replaces the file: a
    PermissionError that carries no Windows number, so the rule here is the
    platform. Measured on 2026-12-09 beside writers of a 50 KB file: each
    refused read went through at the second or the third try, and the longest
    took 22.9 ms. On a Mac and on Linux the error is raised at once. After the
    last pause comes one plain try, and its error is raised, so a file that
    stays unreadable fails as before, about 71 ms later. A caller must not
    answer "no file" or "empty" for that error.
    """
    # Every PermissionError is tried again on Windows, on purpose. The writer
    # can tell its refusal by a Windows number. This refusal carries none, so a
    # read that the access list denies gets the same pauses and then fails.
    for pause in _PAUSES_AFTER_A_REFUSED_REPLACE:
        try:
            return read()
        except PermissionError:
            if not _ON_WINDOWS:
                raise
            time.sleep(pause)
    return read()


def read_text_with_new_tries(path: Path) -> str:
    """Read a UTF-8 text file that another process may replace at this instant."""
    return _read_with_new_tries(lambda: path.read_text(encoding="utf-8"))


def read_bytes_with_new_tries(path: Path) -> bytes:
    """Read a file that another process may replace at this instant, byte for byte."""
    return _read_with_new_tries(path.read_bytes)


def atomic_write(path: Path | str, content: bytes | str) -> None:
    """
    Write content atomically using temp-file + rename pattern.

    Crash between write and rename = temp file orphaned, target intact.
    A replace that Windows refuses for an open file gets a few new tries, so a
    target that stays locked fails about 71 ms later than at the first refusal.

    Args:
        path: Target file path
        content: Content to write (str or bytes)
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Write to temp file in same directory (ensures same filesystem)
    fd, temp_path = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp"
    )

    closed = False
    try:
        if isinstance(content, str):
            content = content.encode('utf-8')
        os.write(fd, content)
        os.fsync(fd)  # Ensure written to disk
        # After this close the number can belong to another open file of the
        # program, so the cleanup below must not close it a second time. The
        # mark comes before the close, because a close that reports an error
        # has still freed the number.
        closed = True
        os.close(fd)

        # Atomic replace (cross-platform; os.rename fails on Windows if target exists)
        replace_with_new_tries(temp_path, path)
    except BaseException:  # Ctrl-C too
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temp_path)  # Clean up temp file
        except OSError:
            pass
        raise


def atomic_write_json(path: Path | str, data: dict) -> None:
    """Write JSON atomically with pretty formatting."""
    import json
    content = json.dumps(data, indent=2, ensure_ascii=False)
    atomic_write(path, content)


if __name__ == "__main__":
    # Quick test
    import sys
    if len(sys.argv) > 1:
        test_path = Path(sys.argv[1])
        atomic_write(test_path, "Test content written atomically")
        print(f"Wrote to {test_path}")
