"""The CCTV service: four jobs that never wait on each other (docs/cctv.md).

- **serve**: the live view on the loopback port, in its own threads;
- **upload**: encrypt and send new footage, heartbeat, fetch receipts;
- **alerts**: read the app's events and send alerts;
- **retention**: keep storage within its limits, once a minute.

Each runs in its own thread with its own error handling, so a slow VPS cannot
delay an alert, and a failed send cannot delay the live view. STOP needs none
of them: it is the marker file the capture app reads (lib/cctv/control.py).
"""
from __future__ import annotations

import signal
import sys
import threading
import time
import traceback
from typing import Callable

from lib.cctv import auth, retention, segments as seg
from lib.cctv.alerts import Alerts, EventTail, default_notifier
from lib.cctv.config import Settings, ensure_private_dir
from lib.cctv.server import Context, make_server, serve_in_thread
from lib.cctv.upload import Uploader

RETENTION_SECONDS = 60
ERROR_REPEAT_SECONDS = 300


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} grip-cctv: {message}", file=sys.stderr, flush=True)


class Loop(threading.Thread):
    """Runs ``step`` every ``interval`` seconds until stopped; an error is logged, never fatal."""

    def __init__(self, name: str, interval: float, step: Callable[[], object], stop: threading.Event) -> None:
        super().__init__(name=name, daemon=True)
        self.interval, self.step, self.stop = interval, step, stop
        self._last_error: tuple[str, float] | None = None

    def _report(self, exc: BaseException) -> None:
        text = f"{type(exc).__name__}: {exc}"
        now = time.time()
        if self._last_error and self._last_error[0] == text and now - self._last_error[1] < ERROR_REPEAT_SECONDS:
            return
        self._last_error = (text, now)
        log(f"{self.name} failed: {text}\n{traceback.format_exc(limit=3)}")

    def run(self) -> None:
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - one job's failure must not stop the others
                self._report(exc)
            self.stop.wait(max(self.interval - (time.monotonic() - started), 0.05))


class Housekeeping:
    """Retention and its storage alert, with receipts from the uploader when it runs."""

    def __init__(self, settings: Settings, alerts: Alerts, uploader: Uploader | None) -> None:
        self.settings, self.alerts, self.uploader = settings, alerts, uploader

    def receipted(self) -> set[str]:
        if self.uploader is None:  # no off-box copy is configured: the cap applies to all footage
            return {f.remote for f in retention.stored_files(self.settings.paths.live)}
        return self.uploader.ledger.all_receipted()

    def step(self) -> None:
        purge = retention.run(self.settings, self.receipted())
        if purge.delete:
            log(f"retention removed {len(purge.delete)} file(s), {purge.freed / 2**20:.0f} MiB")
        self.alerts.storage(purge.warning, purge.emergency)
        if self.uploader is not None:
            on_disk = set(seg.sessions(self.settings.paths.live))
            for session in self.uploader.ledger.sessions_with_sends():
                if session not in on_disk:
                    self.uploader.ledger.forget(session)


def run(settings: Settings) -> int:
    paths = settings.paths
    for folder in (paths.root, paths.state, paths.live, paths.events):
        ensure_private_dir(folder)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    access = auth.build(settings.server, paths.state / "access")
    server = make_server(Context(settings, access))
    serve_in_thread(server)
    log(f"serving on {settings.server.bind}:{settings.server.port}")

    alerts = Alerts(settings, default_notifier(settings), EventTail(paths.events))
    uploader = Uploader(settings) if settings.upload.enabled else None
    if uploader is None:
        log("upload is OFF: footage exists only on this Mac")
    loops = [Loop("alerts", 1.0, alerts.poll, stop),
             Loop("retention", RETENTION_SECONDS, Housekeeping(settings, alerts, uploader).step, stop)]
    if uploader is not None:
        loops.append(Loop("upload", 1.0, uploader.cycle, stop))
    for loop in loops:
        loop.start()
    stop.wait()
    log("stopping")
    server.shutdown()
    return 0
