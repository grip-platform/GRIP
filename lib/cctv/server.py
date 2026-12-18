"""The live-view server on 127.0.0.1:2288, behind Tailscale Serve (docs/cctv.md).

It listens on the loopback address only. Tailscale Serve is the one way in from
the tailnet, and every request then passes the gate in lib/cctv/auth.py. The
only route without the gate is ``/healthz``, which says "ok" and nothing else.

Footage is served from the footage root by name. A path never reaches the disk
unless its session and file name match the contract's patterns, so ``..`` and
other tricks cannot name a file outside the root.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from lib.cctv import control, segments as seg
from lib.cctv.auth import COOKIE, Access, Decision
from lib.cctv.config import Settings
from lib.cctv.upload import app_status
from lib.cctv.viewer import APP_JS, INDEX_HTML, PAIR_HTML

ENDED_AFTER_MS = 30_000
MAX_BODY = 1024
PLAYLIST_RE = re.compile(r"^/live/(\d{8}T\d{6}Z)\.m3u8$")
MEDIA_RE = re.compile(r"^/seg/(\d{8}T\d{6}Z)/(init\.mp4|\d{6}-\d{13}-\d+\.m4s)$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'self'; img-src 'self'; media-src 'self'; script-src 'self'; "
                                "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
                                "form-action 'self'"),
}


@dataclass
class Context:
    settings: Settings
    access: Access
    clock: Callable[[], float] = time.time


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def status(settings: Settings, now_ms: int) -> dict:
    """What the viewer shows: STOP, the app's state, footage age, upload health. Never words."""
    paths = settings.paths
    newest = seg.newest_segment(paths.live)
    app = app_status(paths.app_status, now_ms)
    off = control.off_record(paths)
    beat = _read_json(paths.state / "heartbeat-last.json")
    now_state = _read_json(paths.state / "now.json")
    upload = None
    if beat:
        upload = "ok" if beat.get("delivered") else f"failing ({beat.get('error') or 'unknown'})"
    return {
        "armed": off is None,
        "off_since": off.get("since") if off else None,
        "app": app.get("app", "ok"),
        "capturing": bool(app.get("capturing", False)),
        "lid": app.get("lid", "unknown"),
        "session": newest.session if newest else None,
        "newest_age_s": (now_ms - newest.end_ms) / 1000 if newest else None,
        "people": now_state.get("people"),
        "upload": upload,
    }


def playlist(ctx: Context, session: str, login: str) -> str | None:
    """One session's playlist: a live window, or all of it once the session has ended."""
    live = ctx.settings.paths.live
    found = seg.session_segments(live, session)
    if not found and not seg.has_init(live, session):
        return None
    now_ms = int(ctx.clock() * 1000)
    newest_session = seg.sessions(live)[-1]
    ended = session != newest_session or bool(found and now_ms - found[-1].end_ms > ENDED_AFTER_MS)
    window = found if ended else found[-ctx.settings.server.live_segments:]
    token = ctx.access.media.mint(login, session)
    return seg.build_playlist(window, media_url=lambda s, name: f"/seg/{s}/{name}?t={token}", ended=ended)


class Handler(BaseHTTPRequestHandler):
    server_version = "grip-cctv"
    sys_version = ""
    ctx: Context  # set by make_server

    # --- plumbing ----------------------------------------------------------
    def log_message(self, format: str, *args) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
        return  # requests are not logged; refusals, pairing and STOP are, through _log

    def _log(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        print(f"{stamp} grip-cctv serve: {message}", file=sys.stderr, flush=True)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        for key, value in {**SECURITY_HEADERS, **(extra or {})}.items():
            self.send_header(key, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: dict, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _cookie(self) -> str | None:
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value:
                return value
        return None

    def _refuse(self, decision: Decision) -> None:
        self._log(f"refused {self.command} {urlsplit(self.path).path}: {decision.reason}")
        if decision.status == 401 and self.command == "GET" and urlsplit(self.path).path == "/":
            self._send(303, b"", "text/plain", {"Location": "/pair"})
            return
        self._send(decision.status, f"{decision.reason}\n".encode(), "text/plain")

    # --- dispatch ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - the http.server naming
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        url = urlsplit(self.path)
        if method == "GET" and url.path == "/healthz":
            self._send(200, b"ok\n", "text/plain")
            return
        scoped = MEDIA_RE.match(url.path) or PLAYLIST_RE.match(url.path)
        token = parse_qs(url.query).get("t", [None])[0]
        decision = self.ctx.access.gate.decide(method=method, path=url.path, headers=self.headers,
                                               cookie=self._cookie(), media_session=scoped.group(1) if scoped else None,
                                               media_token=token)
        if not decision.allowed:
            self._refuse(decision)
            return
        route = self._route(method, url.path)
        if route is None:
            self._send(404, b"not found\n", "text/plain")
            return
        route(url.path, decision.login or "")

    def _route(self, method: str, path: str) -> Callable[[str, str], None] | None:
        exact = {
            ("GET", "/"): self._index, ("GET", "/app.js"): self._app_js,
            ("GET", "/pair"): self._pair_form, ("POST", "/pair"): self._pair_post,
            ("GET", "/status.json"): self._status, ("GET", "/still.jpg"): self._still,
            ("POST", "/action/off"): self._act, ("POST", "/action/on"): self._act,
        }
        if (method, path) in exact:
            return exact[(method, path)]
        if method == "GET" and PLAYLIST_RE.match(path):
            return self._playlist
        if method == "GET" and MEDIA_RE.match(path):
            return self._media
        return None

    # --- routes ------------------------------------------------------------
    def _index(self, path: str, login: str) -> None:
        self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")

    def _app_js(self, path: str, login: str) -> None:
        self._send(200, APP_JS.encode(), "text/javascript; charset=utf-8")

    def _pair_form(self, path: str, login: str, message: str = "") -> None:
        self._send(200, PAIR_HTML.replace("__MESSAGE__", message).encode(), "text/html; charset=utf-8")

    def _pair_post(self, path: str, login: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self._send(413, b"too large\n", "text/plain")
            return
        code = parse_qs(self.rfile.read(length).decode("utf-8", "replace")).get("code", [""])[0]
        cookie = self.ctx.access.pairing.redeem(code, login)
        if cookie is None:
            self._log(f"pairing refused for {login}")
            self._send(403, PAIR_HTML.replace("__MESSAGE__", "<p>That code did not work.</p>").encode(),
                       "text/html; charset=utf-8")
            return
        max_age = self.ctx.settings.server.cookie_days * 86_400
        attrs = f"{COOKIE}={cookie}; Path=/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Strict"
        self._log(f"paired a phone for {login}")
        self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": attrs})

    def _status(self, path: str, login: str) -> None:
        data = status(self.ctx.settings, int(self.ctx.clock() * 1000))
        # The player may not send the cookie, so the page plays the playlist with a token.
        data["token"] = self.ctx.access.media.mint(login, data["session"]) if data["session"] else None
        self._json(data)

    def _still(self, path: str, login: str) -> None:
        still = self.ctx.settings.paths.latest_jpg
        if not still.exists():
            self._send(404, b"no frame yet\n", "text/plain")
            return
        self._send(200, still.read_bytes(), "image/jpeg")

    def _act(self, path: str, login: str) -> None:
        paths = self.ctx.settings.paths
        if path.endswith("/off"):
            control.set_off(paths, by=f"phone:{login}")
            self._log(f"STOP engaged by {login}")
            self._json({"armed": False})
        else:
            control.set_on(paths)
            self._log(f"STOP released by {login}")
            self._json({"armed": True})

    def _playlist(self, path: str, login: str) -> None:
        match = PLAYLIST_RE.match(path)
        body = playlist(self.ctx, match.group(1), login) if match else None
        if body is None:
            self._send(404, b"no such session\n", "text/plain")
            return
        self._send(200, body.encode(), "application/vnd.apple.mpegurl")

    def _media(self, path: str, login: str) -> None:
        match = MEDIA_RE.match(path)
        target = self.ctx.settings.paths.live / match.group(1) / match.group(2)
        if not target.is_file():
            self._send(404, b"gone\n", "text/plain")
            return
        data = target.read_bytes()
        rng = RANGE_RE.match(self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            start, end = _range(rng.group(1), rng.group(2), len(data))
            extra = {"Content-Range": f"bytes {start}-{end}/{len(data)}", "Accept-Ranges": "bytes"}
            self._send(206, data[start:end + 1], "video/mp4", extra)
            return
        self._send(200, data, "video/mp4", {"Accept-Ranges": "bytes"})


def _range(first: str, last: str, size: int) -> tuple[int, int]:
    """A single byte range, clamped to the file (RFC 9110 section 14.1.2)."""
    if not first:  # a suffix range: the last N bytes
        return max(size - int(last), 0), size - 1
    start = min(int(first), max(size - 1, 0))
    end = min(int(last), size - 1) if last else size - 1
    return start, max(end, start)


def make_server(ctx: Context) -> ThreadingHTTPServer:
    """A server bound to the loopback address and port in the settings, not yet started."""
    if ctx.settings.server.bind not in LOOPBACK:
        raise ValueError(f"the CCTV server binds to the loopback address only, not {ctx.settings.server.bind!r}")
    handler = type("BoundHandler", (Handler,), {"ctx": ctx})
    server = ThreadingHTTPServer((ctx.settings.server.bind, ctx.settings.server.port), handler)
    server.daemon_threads = True
    return server


def serve_in_thread(server: ThreadingHTTPServer) -> threading.Thread:
    # A short poll makes shutdown take a tenth of a second rather than half of one.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, name="cctv-serve",
                              daemon=True)
    thread.start()
    return thread
