"""Playing footage back on another machine, without the Mac (docs/cctv.md, "Restore").

Input is a copy of the VPS store: ``<session>/<name>.age`` files, or the flat
``<session>__<name>.age`` names used in transit. Output is the decrypted
footage in the capture app's own layout plus one VOD playlist that crosses
sessions with ``EXT-X-DISCONTINUITY``, and, when ffmpeg is present, a single
MP4. Nothing from the Mac is needed: every time and order comes from the names,
and only the age identity, which never lived on the Mac, can decrypt.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

from lib.cctv import segments as seg

Runner = Callable[..., subprocess.CompletedProcess]


def _split(path: Path) -> tuple[str, str] | None:
    """(session, original name) for an encrypted file, from either layout."""
    if not path.name.endswith(".age"):
        return None
    name = path.name[: -len(".age")]
    if "__" in name:
        session, _, name = name.partition("__")
    else:
        session = path.parent.name
    if not seg.SESSION_RE.match(session):
        return None
    if name != seg.INIT_NAME and seg.parse_segment(session, name) is None:
        return None
    return session, name


def decrypt_all(src: Path, identity: Path, out: Path, run: Runner = subprocess.run) -> int:
    """Decrypt every footage file under ``src`` into ``out/<session>/``. Returns the count."""
    count = 0
    for path in sorted(src.rglob("*.age")):
        parts = _split(path)
        if parts is None:
            continue
        session, name = parts
        target = out / session / name
        target.parent.mkdir(parents=True, exist_ok=True)
        done = run(["age", "--decrypt", "-i", str(identity), "-o", str(target), str(path)],
                   capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"age could not decrypt {path.name}: {done.stderr.strip()[:200]}")
        count += 1
    return count


def write_playlist(out: Path) -> Path:
    """One VOD playlist over every session that has its init.mp4."""
    playable = [s for s in seg.all_segments(out) if seg.has_init(out, s.session)]
    text = seg.build_playlist(playable, media_url=lambda session, name: f"{session}/{name}", ended=True)
    target = out / "playlist.m3u8"
    target.write_text(text, encoding="utf-8")
    return target


def to_mp4(playlist: Path, run: Runner = subprocess.run) -> Path | None:
    """Join the footage into one MP4 when ffmpeg is installed; None when it is not."""
    if shutil.which("ffmpeg") is None:
        return None
    target = playlist.with_name("footage.mp4")
    done = run(["ffmpeg", "-v", "error", "-y", "-allowed_extensions", "ALL", "-i", str(playlist), "-c", "copy",
                str(target)], capture_output=True, text=True, timeout=3600)
    if done.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {done.stderr.strip()[:300]}")
    return target


def restore(src: Path, identity: Path, out: Path, run: Runner = subprocess.run, mp4: bool = True) -> dict:
    count = decrypt_all(src, identity, out, run)
    playlist = write_playlist(out)
    newest = seg.newest_segment(out)
    joined = to_mp4(playlist, run) if mp4 and count else None
    return {"files": count, "playlist": str(playlist), "mp4": str(joined) if joined else None,
            "newest_ms": newest.end_ms if newest else None}
