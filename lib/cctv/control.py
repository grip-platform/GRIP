"""STOP and start: the one marker file the capture app obeys (docs/cctv.md, "STOP").

Creating ``control/off`` is the whole of STOP. It needs no network and no other
process, so it works when the VPS, Tailscale and every model are down. The
capture app checks for the marker every second and never deletes it.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

from lib.cctv.config import Paths, ensure_private_dir


def is_off(paths: Paths) -> bool:
    return paths.control_off.exists()


def set_off(paths: Paths, by: str) -> dict:
    """Engage STOP at once; the record says when and from where."""
    ensure_private_dir(paths.control_off.parent)
    record = {"since": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by,
              "t": int(time.time() * 1000)}
    tmp = paths.control_off.with_name(".off.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(tmp, paths.control_off)
    return record


def set_on(paths: Paths) -> bool:
    """Release STOP. Returns whether it was engaged."""
    if not paths.control_off.exists():
        return False
    paths.control_off.unlink()
    return True


def off_record(paths: Paths) -> dict | None:
    try:
        return json.loads(paths.control_off.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"since": "unknown", "by": "unknown"}
