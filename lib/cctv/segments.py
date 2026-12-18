"""Reading the footage the capture app writes, and building HLS playlists from it.

Every fact comes from file names alone (docs/cctv.md, "Segments"), so the same
code works on the Mac, on the VPS store and on a restore machine that has
nothing but a folder of segments. A visible name means a complete file: the
app writes under a temporary dot-name and renames when done.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

SESSION_RE = re.compile(r"^\d{8}T\d{6}Z$")
SEGMENT_RE = re.compile(r"^(\d{6})-(\d{13})-(\d+)\.m4s$")
INIT_NAME = "init.mp4"
TARGET_DURATION_S = 3  # segments are about two seconds; HLS wants a whole-second ceiling


@dataclass(frozen=True, order=True)
class Segment:
    """One finished media segment. Ordered by wall-clock start."""

    start_ms: int
    session: str
    seq: int
    dur_ms: int
    name: str

    @property
    def end_ms(self) -> int:
        return self.start_ms + self.dur_ms

    def path(self, live: Path) -> Path:
        return live / self.session / self.name


def parse_segment(session: str, name: str) -> Segment | None:
    """The segment a file name describes, or None when the name is not one."""
    match = SEGMENT_RE.match(name)
    if match is None or SESSION_RE.match(session) is None:
        return None
    seq, start_ms, dur_ms = (int(part) for part in match.groups())
    return Segment(start_ms=start_ms, session=session, seq=seq, dur_ms=dur_ms, name=name)


def sessions(live: Path) -> list[str]:
    """Session folder names, oldest first (the names sort as times)."""
    if not live.is_dir():
        return []
    return sorted(p.name for p in live.iterdir() if p.is_dir() and SESSION_RE.match(p.name))


def session_segments(live: Path, session: str) -> list[Segment]:
    """The complete segments of one session, in sequence order."""
    folder = live / session
    if not folder.is_dir():
        return []
    found = (parse_segment(session, p.name) for p in folder.iterdir())
    return sorted((s for s in found if s is not None), key=lambda s: s.seq)


def has_init(live: Path, session: str) -> bool:
    return (live / session / INIT_NAME).is_file()


def all_segments(live: Path) -> list[Segment]:
    out: list[Segment] = []
    for session in sessions(live):
        out.extend(session_segments(live, session))
    return out


def newest_segment(live: Path) -> Segment | None:
    """The newest complete segment, looking only as far back as needed."""
    for session in reversed(sessions(live)):
        found = session_segments(live, session)
        if found:
            return found[-1]
    return None


def iso_ms(ms: int) -> str:
    stamp = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def build_playlist(
    segments: Iterable[Segment],
    *,
    media_url: Callable[[str, str], str],
    ended: bool,
) -> str:
    """An HLS media playlist (RFC 8216) for ``segments``.

    ``media_url(session, name)`` gives the URI of a file. Every session's
    segments are preceded by that session's ``EXT-X-MAP`` (its init.mp4), and a
    change of session is marked ``EXT-X-DISCONTINUITY``, because each session
    is a separate encoder run with its own initialisation data. The media
    sequence is the first segment's own sequence number, so a live playlist of
    one session numbers each segment the same way on every reload.
    """
    items = list(segments)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{TARGET_DURATION_S}"]
    lines.append(f"#EXT-X-MEDIA-SEQUENCE:{items[0].seq if items else 0}")
    lines.append("#EXT-X-INDEPENDENT-SEGMENTS")
    current = None
    for seg in items:
        if seg.session != current:
            if current is not None:
                lines.append("#EXT-X-DISCONTINUITY")
            lines.append(f'#EXT-X-MAP:URI="{media_url(seg.session, INIT_NAME)}"')
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{iso_ms(seg.start_ms)}")
            current = seg.session
        lines.append(f"#EXTINF:{seg.dur_ms / 1000:.3f},")
        lines.append(media_url(seg.session, seg.name))
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"
