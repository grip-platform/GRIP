"""Render a work tracker snapshot as a standalone HTML document."""

import base64
import hashlib
import html
from datetime import datetime, timezone

COLUMNS = [
    ("not_started", "No linked work seen"),
    ("in_progress", "In progress"),
    ("done", "Done"),
    ("reviewed", "Reviewed"),
    ("merged", "Merged"),
    ("public", "Public"),
]
FIRST_COLUMN_LIMIT = 30
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_CSS = """
* { box-sizing: border-box; border-radius: 0; }
body {
    background: #EAEAEA;
    color: #000;
    margin: clamp(12px, 2vw, 36px);
    font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    overflow-wrap: anywhere;
}
header { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; }
h1, .title { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; }
h1 { font-size: 2.5rem; letter-spacing: -0.04em; margin: 0 0 1rem; }
.status { margin: 0 0 1rem auto; text-align: right; }
.status.live { color: #555; }
.status.stopped {
    position: absolute; top: 12px; right: 12px;
    border: 2px solid #ea580c; color: #ea580c; padding: 6px;
    font-family: ui-monospace, monospace; font-weight: bold;
}
.board { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px; }
.col { grid-column: span 2; min-width: 0; border-top: 1px solid #000; }
.col:first-child { grid-column: span 3; }
.col:last-child { grid-column: span 1; }
.col-head { font-size: 1rem; text-align: right; margin: 12px 0; }
.count { font-size: 0.8rem; font-weight: normal; }
input { width: 100%; background: transparent; border: 1px solid #000; padding: 8px; font: inherit; }
.card { border: 1px solid #000; padding: 10px; margin-top: 10px; }
.card[hidden]{display:none}
.title { font-size: 1.05rem; font-weight: 600; line-height: 1.2; }
a { color: inherit; }
.meta, .receipt { margin-top: 8px; }
.seal { display: inline-block; width: 9px; height: 9px; border: 2px solid #ea580c; }
.stuck { color: #000; font-weight: bold; }
@media (max-width: 700px) {
    header:has(.stopped) { padding-top: 3rem; }
    .board { grid-template-columns: 1fr; }
    .board .col { grid-column: 1 / -1; }
    [data-col="in_progress"] { order: 1; }
    [data-col="done"] { order: 2; }
    [data-col="reviewed"] { order: 3; }
    [data-col="merged"] { order: 4; }
    [data-col="public"] { order: 5; }
    [data-col="not_started"] { order: 6; }
}
"""

# The scan stores now equal to scanned_at, so a page opened later re-checks "live" against
# the viewer's clock and turns STOPPED once the last scan is more than two intervals old.
_SCRIPT = """(() => {
    const status = document.querySelector('.status[data-scanned-at]');
    if (!status) { return; }
    const scanned = Date.parse(status.dataset.scannedAt);
    const limit = 2000 * Number(status.dataset.intervalS);
    const check = () => {
        if (!(Date.now() - scanned <= limit)) {
            status.className = 'status stopped';
            status.textContent = status.textContent.replace(/^live/, 'STOPPED');
        }
    };
    check();
    setInterval(check, 30000);
})();
(() => {
    const filter = document.getElementById('wb-filter');
    const cards = document.querySelectorAll('[data-col="not_started"] .card');
    filter.addEventListener('input', () => {
        const query = filter.value.toLowerCase();
        for (const card of cards) {
            const title = card.querySelector('.title').textContent.toLowerCase();
            card.hidden = !title.includes(query);
        }
    });
})();"""

# EventSource fires "open" on every connection. The server sends no snapshot when a
# stream reconnects, so a later "open" reloads the page to show what the gap missed.
_SERVER_SCRIPT = """
var es = new EventSource("/events");
var opened = false;
es.addEventListener("open", function () { if (opened) { location.reload(); } opened = true; });
es.addEventListener("board", function () { location.reload(); });"""


def _esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def _utc(value):
    if not isinstance(value, str):
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _short_time(value, *, clock_only=False):
    stamp = _utc(value)
    if stamp is None:
        return value
    clock = f"{stamp:%H:%M}"
    return clock if clock_only else f"{stamp.day:02} {_MONTHS[stamp.month - 1]} {clock}"


def _sort_key(card):
    updated = _utc(card.get("updated_at"))
    # Negate the UTC offset from a fixed epoch to keep IDs ascending on ties.
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return updated is None, epoch - (updated or epoch), str(card.get("id", ""))


def _status(board):
    scan = board.get("scanned_at")
    scanned = _utc(scan)
    now = _utc(board.get("now"))
    interval = board.get("interval_s")
    live = (
        scanned is not None and now is not None
        and isinstance(interval, (int, float))
        and (now - scanned).total_seconds() <= 2 * interval
    )
    state, label = ("live", "live") if live else ("stopped", "STOPPED")
    detail = "no scan yet"
    if scan is not None:
        clock = _short_time(scan or "never", clock_only=True)
        detail = f"last scan {clock}" + (" UTC" if scanned else "")
    attrs = ""
    if live:  # _SCRIPT re-checks this against the viewer's clock
        attrs = f' data-scanned-at="{_esc(scanned.isoformat())}" data-interval-s="{_esc(str(interval))}"'
    return f'<div class="status {state}"{attrs}>{label}, {_esc(detail)}</div>'


def _card(card):
    title = f'<span class="title">{_esc(card.get("title"))}</span>'
    url = card.get("url")
    if isinstance(url, str) and url.startswith("https://"):
        title = f'<a href="{_esc(url)}" rel="noopener noreferrer">{title}</a>'

    parts = ['<article class="card">', title]
    flags = card.get("flags")
    if isinstance(flags, list):
        if "mac_only" in flags:
            parts.append(' <span class="seal" role="img" aria-label="only on this Mac"></span>')
        if "stuck" in flags:
            parts.append(' <span class="stuck">STUCK</span>')
    parts.append('<div class="meta">')
    for field in ("id", "reason"):
        parts.append(f'<div class="{field}">{_esc(card.get(field))}</div>')
    updated = _short_time(card.get("updated_at"))
    parts.append(f'<div class="updated_at">{_esc(updated)}</div>')
    parts.append("</div>")
    if card.get("receipt"):
        parts.append(f'<div class="receipt">{_esc(card["receipt"])}</div>')
    parts.append("</article>")
    return "".join(parts)


def _column(state, label, cards):
    cards.sort(key=_sort_key)
    count = len(cards)
    parts = [
        f'<section class="col" data-col="{state}">',
        f'<h2 class="col-head">{label} <span class="count">{count}</span></h2>',
    ]
    if state == "not_started":
        parts.append('<input id="wb-filter" type="search" placeholder="filter titles" aria-label="Filter the first column">')
        if count > FIRST_COLUMN_LIMIT:
            parts.append(f"<div>showing {FIRST_COLUMN_LIMIT} of {count}</div>")
            cards = cards[:FIRST_COLUMN_LIMIT]
    parts.extend(_card(card) for card in cards)
    parts.append("</section>")
    return "\n".join(parts)


def render_html(board: dict) -> str:
    """Return a self-contained page using only the supplied snapshot and clock."""
    mode = board.get("mode", "static")
    server = mode == "server"
    script = _SCRIPT + (_SERVER_SCRIPT if server else "")
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
    connect = "self" if server else "none"
    refresh = '' if server else '<meta http-equiv="refresh" content="30">'
    groups = {state: [] for state, _ in COLUMNS}
    for card in board.get("cards") or ():
        if isinstance(card, dict):
            state = card.get("state")
            if isinstance(state, str) and state in groups:
                groups[state].append(card)
    columns = "\n".join(_column(state, label, groups[state]) for state, label in COLUMNS)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; script-src 'sha256-{digest}'; connect-src '{connect}'">
{refresh}
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Work board</title>
<style>{_CSS}</style>
</head>
<body>
<header><h1>Work board</h1>{_status(board)}</header>
<main class="board">
{columns}
</main>
<script>{script}</script>
</body>
</html>"""
