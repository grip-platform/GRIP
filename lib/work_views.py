"""Terminal and kanban views of a GRIP work board."""

import unicodedata
from datetime import datetime, timezone

STATES = [
    ("not_started", "No linked work seen"),
    ("in_progress", "In progress"),
    ("done", "Done"),
    ("reviewed", "Reviewed"),
    ("merged", "Merged"),
    ("public", "Public"),
]
TEXT_FIRST_CAP = 10
KANBAN_FIRST_CAP = 12
KANBAN_OTHER_CAP = 20
_COLORS = {
    "not_started": "#64748b",
    "in_progress": "#2563eb",
    "done": "#0d9488",
    "reviewed": "#d97706",
    "merged": "#7c3aed",
    "public": "#16a34a",
}


def _group(board):
    groups = {state: [] for state, _ in STATES}
    for card in board.get("cards") or []:
        if not isinstance(card, dict):
            continue
        state = card.get("state")
        if isinstance(state, str) and state in groups:
            groups[state].append(card)
    for cards in groups.values():
        cards.sort(key=lambda card: str(card.get("updated_at") or ""), reverse=True)
    return groups


def _clean(text):
    if text is None:
        return ""
    return "".join(
        "?" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char
        for char in str(text)
    )


def _parse_time(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        if isinstance(value, str):
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _status_line(board):
    scanned = _parse_time(board.get("scanned_at"))
    if scanned is None:
        return "STOPPED, no scan yet"
    now = _parse_time(board.get("now")) or datetime.now(timezone.utc)
    interval = board.get("interval_s")
    live = (
        isinstance(interval, (int, float))
        and not isinstance(interval, bool)
        and (now - scanned).total_seconds() <= 2 * interval
    )
    word = "live" if live else "STOPPED"
    return f"{word}, last scan {scanned:%H:%M} UTC"


def render_text(board, width=100) -> str:
    """Show full state counts and limit the width of card lines."""
    groups = _group(board)
    lines = [_status_line(board)]
    for state, label in STATES:
        cards = groups[state]
        lines.extend(["", f"{label} ({len(cards)})"])
        if state == "not_started":
            cards = cards[:TEXT_FIRST_CAP]
        for card in cards:
            flags = card.get("flags") or ()
            marker = "M" if "mac_only" in flags else "!" if "stuck" in flags else " "
            prefix = f"{marker} {_clean(card.get('id'))} "
            title = _clean(card.get("title"))[:max(0, width - len(prefix))]
            lines.append((prefix + title)[:max(0, width)])
    return "\n".join(lines)


def _kanban_card(card):
    flags = card.get("flags") or ()
    tags = [str(flag) for flag in flags]
    if isinstance(flags, (set, frozenset)):
        tags.sort()
    return {
        "id": str(card.get("id")),
        "title": str(card.get("title") or "")[:60],
        "description": str(card.get("reason") or ""),
        "priority": "high" if "stuck" in flags else "medium",
        "tags": tags,
    }


def to_kanban(board) -> dict:
    """Build six capped columns in workflow order."""
    groups = _group(board)
    columns = []
    for state, label in STATES:
        cap = KANBAN_FIRST_CAP if state == "not_started" else KANBAN_OTHER_CAP
        columns.append({
            "id": state,
            "heading": label,
            "color": _COLORS[state],
            "cards": [_kanban_card(card) for card in groups[state][:cap]],
        })
    return {"title": "GRIP work", "columns": columns}
