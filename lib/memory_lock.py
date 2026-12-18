"""Locked file operations for MEMORY.md — thin shim over file_lock.py.

All locking logic is now in file_lock.py (canonical implementation).
This module re-exports for backwards compatibility.

Usage unchanged:
    from memory_lock import locked_write, locked_append, locked_read_modify_write
    locked_write(path, content)
    locked_append(path, entry)
    locked_read_modify_write(path, lambda current: current + "\\n- new line\\n")

Every writer that changes MEMORY.md must use ``locked_read_modify_write``, and
every writer that only adds a line to it ``locked_append``. Both hold one lock,
so a line that lands while the index is being rewritten is never discarded. They
raise ``LockTimeoutError`` when the lock stays busy, and the first raises
``UnreadableFileError`` when the index exists and cannot be read.
"""

import sys
from pathlib import Path

# Ensure lib/ is on the path for sibling imports
_lib_dir = str(Path(__file__).resolve().parent)
if _lib_dir not in sys.path:
    sys.path.insert(0, _lib_dir)

from file_lock import (
    LockTimeoutError,
    UnreadableFileError,
    locked_append,
    locked_read_modify_write,
    locked_write,
)

__all__ = ["LockTimeoutError", "UnreadableFileError", "locked_append", "locked_read_modify_write",
           "locked_write"]
