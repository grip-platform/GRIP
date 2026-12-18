"""Alerts from the events the capture app writes (docs/cctv.md, "Events").

What raises an alert, on WhatsApp from this Mac:

- two or more people (3 of the last 5 one-second frames, lib/cctv/presence.py),
  with the frame as a photo and a link to the private viewer; voices heard in
  the last ten seconds are mentioned, but never trigger an alert on their own;
- the lid closing (the camera is covered and the microphone is off), at once;
- the camera or the microphone going missing, and coming back;
- storage that cannot be freed without deleting footage the VPS lacks.

The VPS dead-man sends the alerts that must survive the Mac being taken
(lib/cctv/deadman.py); WhatsApp cannot carry those, because it runs here.

When the operator's outbound brake is on (``grip-stop on``), alerts are held:
written to ``state/held-alerts.jsonl`` and not sent. That is his choice, and
``grip-cctv status`` shows what was held.
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from lib.cctv.config import Settings, ensure_private_dir
from lib.cctv.presence import PresenceMachine

OUTBOUND_STOP = Path.home() / ".claude" / "state" / "session" / "outbound-stop.json"
VOICE_WINDOW_MS = 10_000
TAMPER_TEXT = {
    "lid_closed": "the Mac's lid was closed. The camera is covered and the microphone is off.",
    "lid_open": "the lid is open again.",
    "camera_lost": "the camera stopped working.",
    "camera_back": "the camera is working again.",
    "mic_lost": "the microphone stopped working.",
    "mic_back": "the microphone is working again.",
}
RECOVERY_OF = {"lid_open": "lid_closed", "camera_back": "camera_lost", "mic_back": "mic_lost"}

SendText = Callable[[str, str], dict]
SendPhoto = Callable[[str, Path, str], object]


class EventTail:
    """New lines of the events files, in order, following the change of UTC day."""

    def __init__(self, folder: Path, clock: Callable[[], float] = time.time) -> None:
        self.folder, self.clock = folder, clock
        self.day: str | None = None
        self.offset = 0

    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def _read(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        with path.open("rb") as handle:
            handle.seek(self.offset)
            chunk = handle.read()
        complete = chunk[: chunk.rfind(b"\n") + 1]
        self.offset += len(complete)
        out = []
        for line in complete.decode("utf-8", "replace").splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

    def read_new(self) -> list[dict]:
        today = self._today()
        out: list[dict] = []
        if self.day is None:  # start at the end: old events are not news
            path = self.folder / f"{today}.jsonl"
            self.day, self.offset = today, path.stat().st_size if path.exists() else 0
            return out
        if today != self.day:
            out += self._read(self.folder / f"{self.day}.jsonl")
            self.day, self.offset = today, 0
        out += self._read(self.folder / f"{today}.jsonl")
        return out


class Notifier:
    """Sends to the operator's WhatsApp, or holds when his outbound brake is on."""

    def __init__(self, settings: Settings, recipient: str | None, send_text: SendText, send_photo: SendPhoto,
                 brake: Path = OUTBOUND_STOP) -> None:
        self.settings, self.recipient = settings, recipient
        self.send_text, self.send_photo, self.brake = send_text, send_photo, brake
        self.held_log = ensure_private_dir(settings.paths.state) / "held-alerts.jsonl"

    def notify(self, text: str, photo: Path | None = None) -> str:
        if not self.settings.alerts.whatsapp or not self.recipient:
            return "disabled"
        if self.brake.exists():
            with self.held_log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": int(time.time() * 1000), "text": text}) + "\n")
            return "held"
        try:
            return self._deliver(text, photo)
        except Exception as exc:  # a failed send must never stop the alert loop
            return f"failed: {type(exc).__name__}"

    def _deliver(self, text: str, photo: Path | None) -> str:
        """The photo with the text as its caption; the text alone if the photo fails."""
        if photo is not None:
            try:
                if _photo_ok(self.send_photo(self.recipient, photo, text)):
                    return "sent"
            except Exception:  # noqa: BLE001 - fall back to the text, which matters more
                pass
        result = self.send_text(self.recipient, text)
        return "sent" if result.get("ok") else f"failed: {result.get('error')}"


def _photo_ok(result: object) -> bool:
    """grip-channel answers a failed file send with text, not an exception."""
    text = str(result or "")
    return "FAILED" not in text and "not connected" not in text.lower()


def _clock_text(t_ms: int) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t_ms / 1000))


class Alerts:
    """Turns events into alerts. Call ``poll`` about once a second."""

    def __init__(self, settings: Settings, notifier: Notifier, tail: EventTail) -> None:
        a = settings.alerts
        self.settings, self.notifier, self.tail = settings, notifier, tail
        self.presence = PresenceMachine(min_people=a.min_people, window=a.window, need=a.need,
                                        clear_seconds=a.clear_seconds, cooldown_seconds=a.cooldown_seconds)
        self.last_speech_ms = 0
        self.raised: set[str] = set()
        self.last_storage: str | None = None
        self.snapshots = ensure_private_dir(settings.paths.state / "alert-frames")

    def _link(self) -> str:
        server = self.settings.server
        return f"https://{server.public_host}:{server.public_port}/" if server.public_host else ""

    def _people(self, event: dict) -> str | None:
        people = int(event.get("people", 0))
        self._write_now(event, people)
        alert = self.presence.observe(int(event["t"]), people)
        if alert is None:
            return None
        voices = " Voices heard." if alert.t_ms - self.last_speech_ms <= VOICE_WINDOW_MS else ""
        text = f"GRIP CCTV: {alert.people} people in the attic at {_clock_text(alert.t_ms)}.{voices} {self._link()}"
        return self.notifier.notify(text.strip(), self._snapshot(alert.t_ms))

    def _snapshot(self, t_ms: int) -> Path | None:
        still = self.settings.paths.latest_jpg
        if not still.exists():
            return None
        target = self.snapshots / f"{t_ms}.jpg"
        shutil.copyfile(still, target)
        return target

    def _write_now(self, event: dict, people: int) -> None:
        now = {"t": int(event["t"]), "people": people, "occupied": self.presence.occupied}
        (self.settings.paths.state / "now.json").write_text(json.dumps(now), encoding="utf-8")

    def _tamper(self, event: dict) -> str | None:
        what = str(event.get("what", ""))
        if what not in TAMPER_TEXT:
            return None  # dark and light are lighting, not tamper
        if what in RECOVERY_OF:
            if RECOVERY_OF[what] not in self.raised:
                return None
            self.raised.discard(RECOVERY_OF[what])
        else:
            self.raised.add(what)
        return self.notifier.notify(f"GRIP CCTV: at {_clock_text(int(event['t']))} {TAMPER_TEXT[what]}")

    def handle(self, event: dict) -> str | None:
        kind = event.get("kind")
        if kind == "audio" and event.get("speech"):
            self.last_speech_ms = int(event.get("t", 0))
        if kind == "frame" and "t" in event:
            return self._people(event)
        if kind == "tamper" and "t" in event:
            return self._tamper(event)
        return None

    def poll(self) -> list[str]:
        return [r for r in (self.handle(e) for e in self.tail.read_new()) if r is not None]

    def storage(self, warning: str | None, emergency: bool) -> str | None:
        """Alert on a new storage warning; an emergency is always sent."""
        if warning is None:
            self.last_storage = None
            return None
        if warning == self.last_storage and not emergency:
            return None
        self.last_storage = warning
        return self.notifier.notify(f"GRIP CCTV: {warning}")


def default_notifier(settings: Settings) -> Notifier:
    """The real WhatsApp senders, to the operator's own number from wa_identities."""
    import whatsapp_transport  # lib/ is on sys.path (lib/cctv/__init__.py)
    from wa_identities import operator_jid

    def photo(recipient: str, path: Path, caption: str) -> object:
        return whatsapp_transport.call_tool("channel_send_file", {
            "recipient": recipient, "file_path": str(path), "caption": caption, "as_photo": True})

    return Notifier(settings, operator_jid("GRIP_CCTV_ALERT_RECIPIENT"), whatsapp_transport.post, photo)
