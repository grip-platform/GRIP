"""What a memory record says about itself in the ``---`` block at its top.

The block names the record's kind (``type``: user, feedback, project or reference) and,
for a few records, ``private: true``. Either stands at the top level or under
``metadata:``. Only the block counts. The same line in a record's body says nothing.

This module imports nothing of GRIP, on purpose. ``lib/unified_memory_brief.py`` is a tool
that ``env python3`` can start, and no such tool may reach a writer of signed records
through what it imports (``tests/test_pq_reexec.py``). The memory kernel,
``lib/holistic_synthesiser.py``, reaches one, so these readers do not live there.
"""
from __future__ import annotations

import re

#: How far a block without its closing line is read.
UNCLOSED_SCAN_CHARS = 2_000

_KIND = re.compile(r"^\s*type:\s*[\"']?(\w+)", re.MULTILINE)
_PRIVATE = re.compile(r"^\s*private:\s*true\s*$", re.MULTILINE)


def frontmatter(text: str) -> str:
    """The block at the top of a record, read to its closing line, or "" when it has none.

    It is not cut at a fixed length. A long quoted description pushes a ``private: true``
    line past any window, and a marker that is cut off is a record that goes public
    (Codex on GRIP#7797). Only a block with no closing line is read for a fixed length.
    """
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[:end] if end != -1 else text[:UNCLOSED_SCAN_CHARS]


def kind(text: str) -> str:
    """The kind a record names, or "" when it names none."""
    found = _KIND.search(frontmatter(text))
    return found.group(1) if found else ""


def is_private(text: str) -> bool:
    """True when a record declares ``private: true``."""
    return bool(_PRIVATE.search(frontmatter(text)))
