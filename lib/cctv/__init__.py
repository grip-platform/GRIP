"""GRIP CCTV: the service half of the attic camera (docs/cctv.md).

The Swift app in apps/cctv/ owns the camera and the microphone and writes
footage under the footage root. These modules read what it writes: they serve
the live view, upload encrypted footage off the Mac, send alerts and keep the
storage within its limits. lib/cctv/deadman.py runs on the VPS instead, as a
single self-contained file.

Every module in GRIP's ``lib/`` is imported by its bare name (``claude_dir``,
``whatsapp_transport``), so the directory is put on ``sys.path`` here, once,
before any sibling import (the ``lib/find_my`` pattern).
"""
from __future__ import annotations

import sys
from pathlib import Path

_LIB = Path(__file__).resolve().parent.parent  # <checkout>/lib
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
