"""CLAUDE_DIR portability shim.

Resolves the GRIP install directory with env-var override, so containerised /
CI / multi-user-server deployments can point GRIP at a non-home path without
patching code.

Canonical per ``rules/path-portability.md``:

    Use ``$HOME/.claude/`` or ``${CLAUDE_DIR:-$HOME/.claude}``.

This shim is the single source of truth for the resolution.

Resolution order
----------------
1. ``$CLAUDE_DIR`` environment variable (non-empty, post-strip) — wins.
2. ``$HOME/.claude`` (default, unchanged from prior behaviour).

Empty / whitespace-only ``CLAUDE_DIR`` falls back to the default so an
unintentional ``export CLAUDE_DIR=""`` does not break callers.

Backward compatibility
----------------------
Callers may continue to cache the result at module load time::

    from claude_dir import get_claude_dir
    CLAUDE_DIR = get_claude_dir()

This matches the pre-existing pattern in ``lib/grip_session_sync.py`` et al.
Tests that need fresh resolution (e.g. after mutating ``$CLAUDE_DIR`` mid-
test) should call ``get_claude_dir()`` directly rather than rely on the
cached constant.

Linked worktrees
----------------
GRIP's worktree advice sets ``CLAUDE_DIR`` to a linked git worktree, and
``state/`` is gitignored, so the signing keys and the signed decision and
memory chains exist only in the install's main checkout. ``install_dir`` maps a
linked worktree to that checkout, and each resolver of those paths goes through
it, so a worktree session signs with its install's keys and writes its
install's chains. ``GRIP_WORKTREE_USES_INSTALL=0`` keeps a worktree on its own
folder; the test suite sets it, so no test writes into the live chains.

Out of scope
------------
- Path injection / untrusted-input handling: the env var is operator-
  controlled, not an untrusted surface (per
  ``rules/untrusted-content-capability-lock.md``).
- Symlink resolution: ``Path.expanduser().resolve()`` resolves through
  symlinks transparently, which is the correct behaviour for a
  portability shim (symlinks should be invisible to callers).
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["WORKTREE_USES_INSTALL_ENV", "get_claude_dir", "install_dir", "main_checkout"]

#: ``0`` keeps a linked worktree on its own folder instead of its install's.
WORKTREE_USES_INSTALL_ENV = "GRIP_WORKTREE_USES_INSTALL"


def get_claude_dir() -> Path:
    """Resolve the GRIP install directory.

    Returns
    -------
    Path
        ``$CLAUDE_DIR`` (expanded + resolved) when set and non-empty;
        otherwise ``$HOME/.claude``.

    Examples
    --------
    Default (no env)::

        >>> import os; os.environ.pop("CLAUDE_DIR", None)
        >>> get_claude_dir() == Path.home() / ".claude"
        True

    Override::

        >>> os.environ["CLAUDE_DIR"] = "/opt/grip"
        >>> get_claude_dir() == Path("/opt/grip").resolve()
        True
    """
    env = os.environ.get("CLAUDE_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".claude"


def main_checkout(path: Path) -> Path | None:
    """The main checkout of the linked git worktree at ``path``, or None.

    A linked worktree's ``.git`` is a FILE, ``gitdir: <common>/worktrees/<name>``,
    and only that folder holds a ``commondir`` file naming the shared ``.git``. A
    submodule's ``.git`` file points at ``.git/modules/<name>``, which has no
    ``commondir``, so it is never taken for a worktree. Read from files, with no
    subprocess, because the signer asks on every record; any doubt answers None.
    """
    try:
        marker = (path / ".git").read_text(encoding="utf-8").strip()
        if not marker.startswith("gitdir:"):
            return None
        gitdir = (path / marker[len("gitdir:"):].strip()).resolve()
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent != common or common.name != ".git":
        return None
    return common.parent


def install_dir(path: Path) -> Path:
    """The folder whose keys and chains ``path`` uses.

    That is the main checkout when ``path`` is a linked git worktree of it, and
    ``path`` itself for anything else, or when ``GRIP_WORKTREE_USES_INSTALL`` is
    ``0``.
    """
    if os.environ.get(WORKTREE_USES_INSTALL_ENV, "").strip() == "0":
        return path
    main = main_checkout(path)
    return path if main is None else main
