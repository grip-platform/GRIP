"""The digest a source keeps for the read-only agent: its newest entries inside a window.

Two sources keep one: the list watch (list messages) and the issue watch (issue
comments). Both follow the same rule, so the rule lives here once.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .schedule import parse_iso


def merge_recent(old: list[dict], new: list[dict], *, key: str, now: datetime, days: int, cap: int) -> list[dict]:
    """The window's entries, newest first. An entry of this tick replaces an older
    copy with the same ``key``. Anything older than ``days`` days, or without a
    readable ``date``, drops out. At most ``cap`` entries are kept."""
    by_id = {e[key]: e for e in old if e.get(key)}
    by_id.update({e[key]: e for e in new})
    floor = now - timedelta(days=days)
    keep = [e for e in by_id.values() if (when := parse_iso(e.get("date"))) is not None and when >= floor]
    keep.sort(key=lambda e: e.get("date") or "", reverse=True)
    return keep[:cap]
