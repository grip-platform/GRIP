"""Context memory-chain HEAD pointer — the thin chain-position shim (P3).

``state/precog/context-HEAD.txt`` holds the id of the latest context node.
Reads/writes are atomic (write-temp + ``os.replace``) so a concurrent reader
never observes a half-written pointer. ``read_latest()`` is the single shim
every reader routes through (``kono_preload`` / ``holistic_synthesiser`` /
``/recall`` / ``/save`` — design §7).

This module is the READ side of the chain: it performs NO signing/crypto and
imports NO HAL/LLM module. The P3 import-isolation lint
(``tests/test_context_chain.py::test_verify_path_imports_no_hal_or_llm``)
makes that a compile-time fact, not a convention.

Design: GRIP ``drafts/happi-context-event-memory-chain-design.md`` §4, §7.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

try:  # the linked-worktree rule has one home, lib/claude_dir.py
    from lib.claude_dir import install_dir
except ImportError:  # loaded as a bare module, with only lib/ on sys.path
    from claude_dir import install_dir

# Mirrors lib/precog/idr.py::_default_idr_path: CLAUDE_DIR, or for a linked
# worktree its install's folder, where the chain this pointer heads lives.
_DEFAULT_HEAD_PATH = (
    install_dir(Path(os.environ.get("CLAUDE_DIR", Path.home() / ".claude")))
    / "state" / "precog" / "context-HEAD.txt"
)

# Seconds to wait before each new try, after Windows refused the pointer.
#
# Windows refuses os.replace while any other process has the pointer open,
# whatever that process opened it for, and it refuses a read while another
# process replaces the pointer. Measured on 2026-12-09 with Python 3.13.3 on
# Windows 11: PermissionError with WinError 5 for the replace, and
# PermissionError with no Windows number for the read. The other process is a
# reader or a second writer and is done within milliseconds. These are the five
# pauses of Git's Windows layer (compat/mingw.c), together 71 ms, the same ones
# that GRIP's shared atomic writer uses. This module writes them out itself, so
# that it needs no module that the idr-chain package does not carry.
_PAUSES_AFTER_A_REFUSAL = (0.0, 0.001, 0.010, 0.020, 0.040)

# What Windows answers when another process has a file of the replace open:
# ERROR_ACCESS_DENIED and ERROR_SHARING_VIOLATION.
_OPEN_IN_ANOTHER_PROCESS = (5, 32)

# True on Windows. A module constant, so a test can run both rules on any platform.
_ON_WINDOWS = os.name == "nt"


def _session_path(base: Path) -> Path:
    """B2 per-session namespacing — insert the current session's 4-char hex
    prefix into ``base``'s filename stem so two concurrent ``~/.claude`` sessions
    keep INDEPENDENT, non-interleaving chains/HEADs (``context-HEAD.txt`` →
    ``context-HEAD-a7b2.txt``). Derives the prefix from the live ``task_namespace``
    session resolver (DRY — same sanitisation that namespaces tasks), so a raw
    ``CLAUDE_SESSION_ID`` containing path separators can never reach a filename.

    BACK-COMPAT (the safety contract): when no session id is set —
    ``CLAUDE_SESSION_ID`` empty AND no breadcrumb — ``task_namespace`` would fall
    back to a per-PID prefix; we suppress that here and return ``base`` UNCHANGED,
    so today's single-session behaviour (and the monkeypatched-base e2e test) is
    byte-identical. The prefix is applied ONLY when an actual session id exists."""
    from task_namespace import _resolve_session_id, session_prefix  # noqa: E402

    sid = os.environ.get("CLAUDE_SESSION_ID", "").strip()
    if not sid:
        # Only an explicit session id namespaces; a PID/breadcrumb fallback would
        # break legacy single-session byte-identity, so resolve-but-only-if-real.
        resolved = _resolve_session_id()
        if resolved.startswith("pid-"):
            return base  # no real session id → legacy path, unchanged
    return base.with_name(f"{base.stem}-{session_prefix()}{base.suffix}")


def head_path(path: Path | None = None) -> Path:
    return path or _session_path(_DEFAULT_HEAD_PATH)


def _refused_for_an_open_file(error: OSError) -> bool:
    """True for the refusal that Windows gives while another process has a file open."""
    try:
        return error.winerror in _OPEN_IN_ANOTHER_PROCESS
    except AttributeError:  # on a Mac and on Linux an OSError has no winerror
        return False


def _replace_with_new_tries(tmp: Path, p: Path) -> None:
    """Move the temp sibling over the pointer, with new tries for an open file.

    Only the refusal that Windows gives for an open file is tried again. Every
    other error is raised at once, and so is every error on a Mac and on Linux.
    After the last pause comes one plain try, so a pointer that stays locked
    fails as it did before.
    """
    for pause in _PAUSES_AFTER_A_REFUSAL:
        try:
            os.replace(tmp, p)
            return
        except PermissionError as error:
            if not _refused_for_an_open_file(error):
                raise
            time.sleep(pause)
    os.replace(tmp, p)


def _read_with_new_tries(p: Path) -> str:
    """Read the pointer, with new tries while Windows refuses the read.

    A read that meets a replace of the pointer is refused on Windows with a
    PermissionError that carries no Windows number, so the rule here is the
    platform. On a Mac and on Linux the error is raised at once. After the last
    pause comes one plain try, and its error is raised: a refused read is never
    answered as "no head", because the next node would then link to the genesis
    anchor.

    A read that the account's access list denies carries no Windows number
    either (measured), so the two cannot be told apart. Such a read fails with
    the same error as before, about 71 ms later.
    """
    for pause in _PAUSES_AFTER_A_REFUSAL:
        try:
            return p.read_text(encoding="utf-8")
        except PermissionError:
            if not _ON_WINDOWS:
                raise
            time.sleep(pause)
    return p.read_text(encoding="utf-8")


def _remove_quietly(tmp: Path) -> None:
    """Remove the temp sibling of a write that failed. The write's own error is the one to raise."""
    try:
        os.unlink(tmp)
    except OSError:
        pass


def read_head(path: Path | None = None) -> str | None:
    """Return the latest context node id, or ``None`` if the chain has no head."""
    p = head_path(path)
    if not p.exists():
        return None
    head = _read_with_new_tries(p).strip()
    return head or None


def write_head(node_id: str, path: Path | None = None) -> None:
    """Atomically point HEAD at ``node_id``: write a temp sibling then
    ``os.replace`` (atomic rename on POSIX) so readers see all-or-nothing.
    A replace that Windows refuses for an open pointer gets a few new tries.
    When the write of the sibling or the replace fails, the temp sibling is
    removed and the error is raised."""
    p = head_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(node_id.strip() + "\n", encoding="utf-8")
        _replace_with_new_tries(tmp, p)
    except OSError:
        _remove_quietly(tmp)
        raise


def read_latest(chain_path: Path | None = None, head_pointer: Path | None = None) -> Any:
    """Canonical reader shim — resolve HEAD and return the latest context node
    (``PrecogIDR``) or ``None``. Local import of ``context_chain`` keeps this
    module load import-clean (no chain/forest deps at import time)."""
    from lib.context_chain import read_context_chain  # noqa: E402 (deferred; avoids cycle)

    head = read_head(head_pointer)
    if head is None:
        return None
    chain = read_context_chain(head=head, path=chain_path)
    return chain[-1] if chain else None
