"""Copying footage off the Mac: encrypt, send, and wait for the VPS's receipt.

Order matters (RFC 8216 ``EXT-X-MAP``): a session's ``init.mp4`` is sent before
any of its segments, because a segment cannot be played without it. Each file
is encrypted with ``age`` to recipients whose identity is kept off the Mac and
off the VPS, written to the VPS under a temporary dot-name and renamed, so the
receiver never sees half a file.

A file counts as off the Mac only when the VPS has written a receipt for it
whose SHA-256 matches the ciphertext that was sent. The receiver writes those
receipts (lib/cctv/deadman.py); this side fetches them with ``reget``, which
downloads only what was appended since the last fetch. Retention deletes a
local segment only after its receipt (lib/cctv/retention.py).

The ciphertext waits in the outbox until it is confirmed sent, so a retry sends
the same bytes and the receipt still matches.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from lib.cctv import segments as seg
from lib.cctv.config import Settings, ensure_private_dir

INCOMING = "incoming"
RECEIPTS = "receipts"
HEARTBEAT_NAME = "heartbeat.json"
APP_STATUS_STALE_MS = 10_000

Runner = Callable[..., subprocess.CompletedProcess]


def remote_name(session: str, name: str) -> str:
    """The flat name a file has on the VPS: ``<session>__<name>.age``."""
    return f"{session}__{name}.age"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    """Complete lines only: a half-written last line is left for the next read."""
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True):
        if not line.endswith("\n"):
            break
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


class Ledger:
    """What was sent, and what the VPS has receipted, one file per session."""

    def __init__(self, state: Path) -> None:
        self.sent_dir = ensure_private_dir(state / "sent")
        self.receipts_dir = ensure_private_dir(state / "receipts")
        self._sent: dict[str, dict[str, str]] = {}

    def sent(self, session: str) -> dict[str, str]:
        """remote name -> SHA-256 of the ciphertext sent, latest send winning."""
        if session not in self._sent:
            rows = _read_jsonl(self.sent_dir / f"{session}.jsonl")
            self._sent[session] = {r["name"]: r["sha256"] for r in rows if "name" in r and "sha256" in r}
        return self._sent[session]

    def record_sent(self, session: str, name: str, digest: str, size: int, now_ms: int) -> None:
        line = json.dumps({"name": name, "sha256": digest, "bytes": size, "sent_ms": now_ms})
        with (self.sent_dir / f"{session}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self.sent(session)[name] = digest

    def receipts_path(self, session: str) -> Path:
        return self.receipts_dir / f"{session}.jsonl"

    def receipted(self, session: str) -> set[str]:
        """Remote names whose latest receipt matches the latest ciphertext sent."""
        latest = {r["name"]: r.get("sha256") for r in _read_jsonl(self.receipts_path(session)) if "name" in r}
        sent = self.sent(session)
        return {name for name, digest in latest.items() if digest and sent.get(name) == digest}

    def sessions_with_sends(self) -> list[str]:
        return sorted(p.stem for p in self.sent_dir.glob("*.jsonl"))

    def all_receipted(self) -> set[str]:
        out: set[str] = set()
        for session in self.sessions_with_sends():
            out |= self.receipted(session)
        return out

    def forget(self, session: str) -> None:
        """Drop a session's records once none of its files remain locally."""
        for path in (self.sent_dir / f"{session}.jsonl", self.receipts_path(session)):
            path.unlink(missing_ok=True)
        self._sent.pop(session, None)


@dataclass(frozen=True)
class Item:
    session: str
    name: str
    path: Path

    @property
    def remote(self) -> str:
        return remote_name(self.session, self.name)


def _session_items(live: Path, session: str, sent: dict[str, str]) -> list[Item]:
    """One session's unsent files, init.mp4 first; nothing until init.mp4 exists."""
    items: list[Item] = []
    if remote_name(session, seg.INIT_NAME) not in sent:
        if not seg.has_init(live, session):
            return []  # the app writes init.mp4 first; its segments wait for it
        items.append(Item(session, seg.INIT_NAME, live / session / seg.INIT_NAME))
    items.extend(Item(session, s.name, s.path(live)) for s in seg.session_segments(live, session)
                 if remote_name(session, s.name) not in sent)
    return items


def pending(live: Path, ledger: Ledger, limit: int, done: set[str] | None = None) -> list[Item]:
    """The next files to send: per session, init.mp4 first, then segments in order.

    A segment is never returned unless its session's init.mp4 has been sent or
    comes before it in the same list, so the VPS never holds a segment it
    cannot play. ``done`` names finished sessions with nothing left to send;
    they are skipped, and sessions found finished are added to it.
    """
    out: list[Item] = []
    names = seg.sessions(live)
    for session in names:
        if done is not None and session in done:
            continue
        items = _session_items(live, session, ledger.sent(session))
        if not items and done is not None and session != names[-1] and seg.has_init(live, session):
            done.add(session)  # an older session never gains files: it is finished
        out.extend(items)
        if len(out) >= limit:
            break
    return out[:limit]


def encrypt(src: Path, dst: Path, recipients: Iterable[str], run: Runner = subprocess.run) -> None:
    """Encrypt ``src`` to ``dst`` with age; ``dst`` appears only when complete."""
    keys = list(recipients)
    if not keys:
        raise ValueError("no age recipients configured: footage would leave the Mac unencrypted")
    tmp = dst.with_name("." + dst.name + ".tmp")
    argv = ["age", "--encrypt"]
    for key in keys:
        argv += ["-r", key]
    argv += ["-o", str(tmp), str(src)]
    done = run(argv, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"age failed: {done.stderr.strip()[:200]}")
    os.replace(tmp, dst)


def sftp_argv(settings: Settings, batch: Path, control_path: Path) -> list[str]:
    """The sftp command. The VPS host key is pinned on first contact in the CCTV's own
    known_hosts file (the path is the tailnet's encrypted link), and must match ever after."""
    up = settings.upload
    return [
        "sftp", "-q", "-b", str(batch), "-P", str(up.port),
        "-i", str(Path(up.key).expanduser()),
        "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={settings.paths.state / 'known_hosts'}",
        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=auto", "-o", f"ControlPath={control_path}", "-o", "ControlPersist=120",
        f"{up.user}@{up.host}",
    ]


def _quote(path: str) -> str:
    """sftp batch files take double-quoted paths; ours never contain quotes."""
    if '"' in path or "\n" in path:
        raise ValueError(f"unsafe path for an sftp batch: {path!r}")
    return f'"{path}"'


def put_commands(local: Path, remote: str) -> list[str]:
    """Write under a dot-name, then rename, so the receiver never sees half a file."""
    tmp = f"{INCOMING}/.{remote}.tmp"
    return [f"put {_quote(str(local))} {_quote(tmp)}", f"rename {_quote(tmp)} {_quote(INCOMING + '/' + remote)}"]


def app_status(path: Path, now_ms: int) -> dict:
    """The capture app's status, or a stale marker when it has stopped writing it."""
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"app": "missing"}
    if not isinstance(status, dict) or now_ms - int(status.get("t", 0)) > APP_STATUS_STALE_MS:
        return {"app": "stale"}
    return status


def heartbeat(settings: Settings, newest_sent_end_ms: int | None, backlog: int, now_ms: int) -> dict:
    """What the VPS dead-man needs: armed or not, and how fresh the footage is.

    Times are the Mac's clock. The dead-man compares ``sent_ms`` with the other
    two Mac times, and its own clock only with the file's arrival, so a clock
    difference between the machines cannot cause or hide an alarm.
    """
    paths = settings.paths
    newest = seg.newest_segment(paths.live)
    status = app_status(paths.app_status, now_ms)
    return {
        "v": 1,
        "sent_ms": now_ms,
        "armed": not paths.control_off.exists(),
        "capturing": bool(status.get("capturing", False)),
        "app": status.get("app", "ok"),
        "lid": status.get("lid", "unknown"),
        "newest_segment_ms": newest.end_ms if newest else None,
        "newest_sent_ms": newest_sent_end_ms,
        "backlog": backlog,
    }


class Uploader:
    """One upload cycle at a time; the service calls ``cycle`` about once a second."""

    def __init__(self, settings: Settings, run: Runner = subprocess.run, clock: Callable[[], float] = time.time):
        self.settings = settings
        self.run = run
        self.clock = clock
        state = ensure_private_dir(settings.paths.state)
        self.ledger = Ledger(state)
        self.outbox = ensure_private_dir(state / "outbox")
        self.control = state / "cm-%C"
        self.newest_sent_end_ms: int | None = None
        self.done_sessions: set[str] = set()
        self._last_heartbeat = 0.0
        self._last_receipts = 0.0
        self.last_error: str | None = None

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _batch(self, commands: list[str]) -> bool:
        with tempfile.NamedTemporaryFile("w", dir=self.outbox, prefix=".batch-", suffix=".txt",
                                         delete=False, encoding="utf-8") as handle:
            handle.write("\n".join(commands) + "\n")
            batch = Path(handle.name)
        try:
            done = self.run(sftp_argv(self.settings, batch, self.control), capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            self.last_error = "sftp timed out"
            return False
        finally:
            batch.unlink(missing_ok=True)
        self.last_error = None if done.returncode == 0 else (done.stderr or "sftp failed").strip()[:300]
        return done.returncode == 0

    def _ciphertext(self, item: Item) -> Path:
        target = self.outbox / item.remote
        if not target.exists():
            encrypt(item.path, target, self.settings.upload.recipients, self.run)
        return target

    def _prepare(self, items: list[Item]) -> list[tuple[Item, Path]]:
        prepared: list[tuple[Item, Path]] = []
        for item in items:
            if not item.path.exists():
                break  # retention removed it after a receipt; the next scan moves on
            prepared.append((item, self._ciphertext(item)))
        return prepared

    def _confirm(self, prepared: list[tuple[Item, Path]]) -> None:
        now_ms = self._now_ms()
        for item, cipher in prepared:
            self.ledger.record_sent(item.session, item.remote, sha256_file(cipher), cipher.stat().st_size, now_ms)
            cipher.unlink(missing_ok=True)
            found = seg.parse_segment(item.session, item.name)
            if found is not None:
                self.newest_sent_end_ms = max(self.newest_sent_end_ms or 0, found.end_ms)

    def send_pending(self) -> int:
        """Send the next batch of files; returns how many were confirmed sent."""
        items = pending(self.settings.paths.live, self.ledger, self.settings.upload.batch_max, self.done_sessions)
        prepared = self._prepare(items)
        commands = [c for item, cipher in prepared for c in put_commands(cipher, item.remote)]
        if not commands or not self._batch(commands):
            return 0
        self._confirm(prepared)
        return len(prepared)

    def send_heartbeat(self, backlog: int) -> bool:
        now_ms = self._now_ms()
        beat = heartbeat(self.settings, self.newest_sent_end_ms, backlog, now_ms)
        local = self.outbox / HEARTBEAT_NAME
        local.write_text(json.dumps(beat), encoding="utf-8")
        ok = self._batch(put_commands(local, HEARTBEAT_NAME))
        (self.settings.paths.state / "heartbeat-last.json").write_text(
            json.dumps({**beat, "delivered": ok, "error": self.last_error}), encoding="utf-8")
        return ok

    def fetch_receipts(self) -> bool:
        """Append the VPS's new receipt lines for every session still awaiting some."""
        commands = []
        for session in self.ledger.sessions_with_sends():
            if set(self.ledger.sent(session)) - self.ledger.receipted(session):
                local = self.ledger.receipts_path(session)
                local.touch(exist_ok=True)
                commands.append(f"-reget {_quote(RECEIPTS + '/' + session + '.jsonl')} {_quote(str(local))}")
        return self._batch(commands) if commands else True

    def backlog(self) -> int:
        return len(pending(self.settings.paths.live, self.ledger, limit=100_000, done=self.done_sessions))

    def cycle(self) -> dict:
        """Send what is pending; heartbeat and fetch receipts when they are due."""
        sent = self.send_pending()
        now = self.clock()
        up = self.settings.upload
        beat = None
        if now - self._last_heartbeat >= up.heartbeat_seconds:
            beat = self.send_heartbeat(self.backlog())
            self._last_heartbeat = now
        if now - self._last_receipts >= up.receipts_seconds:
            self.fetch_receipts()
            self._last_receipts = now
        return {"sent": sent, "heartbeat": beat, "error": self.last_error}
