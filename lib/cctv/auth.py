"""Who may see the camera: the access rules for the live view (docs/cctv.md).

Being on the tailnet proves nothing: it has hundreds of peers. Every request
must pass three checks, in this order:

1. **Host.** The ``Host`` header names the Tailscale Serve address. A browser
   tricked into calling ``127.0.0.1:2288`` (DNS rebinding) fails here.
2. **Login.** Tailscale Serve adds ``Tailscale-User-Login`` for the tailnet
   user who made the request; it must be on the allowlist. A tagged device
   has no user login and is refused. Serve overwrites a forged login and a
   forged ``X-Forwarded-For`` (measured on this tailnet, 2026-12-11), so when
   ``allowed_nodes`` is set, the calling device's tailnet address must be on it
   too: the operator's login is on every node he owns, servers included.
3. **Session.** A CCTV-only cookie, issued once in exchange for a one-time
   pairing code and bound to that login. Video segments may instead carry a
   short-lived token that a cookie-authenticated playlist minted for the same
   login and session, because a phone's video player does not always send
   cookies. Actions (STOP and start) need the cookie, a same-origin ``Origin``
   header and the ``X-GRIP-CCTV`` header, never a token.

Pairing codes and cookies are stored as SHA-256 hashes, so a copy of the state
folder cannot be replayed. The media-token key is random per install.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from lib.cctv.config import ServerSettings, ensure_private_dir

COOKIE = "grip_cctv"
LOGIN_HEADER = "Tailscale-User-Login"
ACTION_HEADER = "X-GRIP-CCTV"
PAIR_FAILURES_MAX = 5
PAIR_LOCKOUT_S = 600
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I/L to misread
Clock = Callable[[], float]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class JsonStore:
    """Small JSON files in a private folder, written atomically, one lock for all."""

    def __init__(self, folder: Path) -> None:
        self.folder = ensure_private_dir(folder)
        self.lock = threading.Lock()

    def load(self, name: str) -> dict:
        try:
            data = json.loads((self.folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, name: str, data: dict) -> None:
        tmp = self.folder / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, self.folder / name)

    def secret(self, name: str, size: int = 32) -> bytes:
        """A random secret created once, readable by the owner only."""
        path = self.folder / name
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(size))
        return path.read_bytes()


class Sessions:
    """Paired phones: a cookie token, stored hashed, bound to one login."""

    FILE = "sessions.json"

    def __init__(self, store: JsonStore, cookie_days: int, clock: Clock = time.time) -> None:
        self.store, self.cookie_days, self.clock = store, cookie_days, clock

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def create(self, login: str) -> str:
        token = secrets.token_urlsafe(32)
        sessions = self.store.load(self.FILE)
        sessions[_sha(token)] = {"login": login, "created_ms": self._now_ms(),
                                 "expires_ms": self._now_ms() + self.cookie_days * 86_400_000}
        self.store.save(self.FILE, sessions)
        return token

    def login_for(self, token: str | None) -> str | None:
        if not token:
            return None
        entry = self.store.load(self.FILE).get(_sha(token))
        if not entry or entry.get("expires_ms", 0) <= self._now_ms():
            return None
        return entry.get("login")

    def revoke_all(self) -> int:
        with self.store.lock:
            count = len(self.store.load(self.FILE))
            self.store.save(self.FILE, {})
            self.store.save(Pairing.FILE, {})
        return count


class Pairing:
    """One-time codes that a phone exchanges, once, for a session cookie."""

    FILE = "pairing.json"

    def __init__(self, store: JsonStore, sessions: Sessions, minutes: int, clock: Clock = time.time) -> None:
        self.store, self.sessions, self.minutes, self.clock = store, sessions, minutes, clock
        self._failures: list[float] = []

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def new_code(self) -> str:
        """A ten-letter code valid for ``minutes``; only its hash is stored."""
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
        with self.store.lock:
            now = self._now_ms()
            codes = {k: v for k, v in self.store.load(self.FILE).items() if v.get("expires_ms", 0) > now}
            codes[_sha(code)] = {"expires_ms": now + self.minutes * 60_000}
            self.store.save(self.FILE, codes)
        return code

    def _locked_out(self) -> bool:
        now = self.clock()
        self._failures = [t for t in self._failures if now - t < PAIR_LOCKOUT_S]
        return len(self._failures) >= PAIR_FAILURES_MAX

    def redeem(self, code: str, login: str) -> str | None:
        """A new cookie for ``login`` when ``code`` is valid and unused, else None."""
        with self.store.lock:
            if self._locked_out():
                return None
            codes = self.store.load(self.FILE)
            entry = codes.pop(_sha(code.strip().upper()), None)
            if entry is None or entry.get("expires_ms", 0) <= self._now_ms():
                self._failures.append(self.clock())
                return None
            self.store.save(self.FILE, codes)
        return self.sessions.create(login)


class MediaTokens:
    """Short-lived tokens that let a video player fetch one session's files."""

    def __init__(self, key: bytes, seconds: int, clock: Clock = time.time) -> None:
        self.key, self.seconds, self.clock = key, seconds, clock

    def _mac(self, login: str, session: str, expires_ms: int) -> bytes:
        message = f"{login}\n{session}\n{expires_ms}".encode()
        return hmac.new(self.key, message, hashlib.sha256).digest()[:16]

    def mint(self, login: str, session: str) -> str:
        expires_ms = int(self.clock() * 1000) + self.seconds * 1000
        return _b64(expires_ms.to_bytes(8, "big") + self._mac(login, session, expires_ms))

    def valid(self, token: str, login: str, session: str) -> bool:
        try:
            raw = _unb64(token)
        except (ValueError, TypeError):
            return False
        if len(raw) != 24:
            return False
        expires_ms = int.from_bytes(raw[:8], "big")
        if expires_ms <= int(self.clock() * 1000):
            return False
        return hmac.compare_digest(raw[8:], self._mac(login, session, expires_ms))


@dataclass(frozen=True)
class Decision:
    allowed: bool
    status: int
    reason: str
    login: str | None = None


class Gate:
    """The three checks, in order: host, login, then cookie or media token."""

    def __init__(self, server: ServerSettings, sessions: Sessions, media: MediaTokens) -> None:
        self.server, self.sessions, self.media = server, sessions, media

    def _hosts(self) -> set[str]:
        name, port = self.server.public_host, self.server.public_port
        return {name, f"{name}:{port}"} if name else set()

    def host_ok(self, host: str | None) -> bool:
        return bool(host) and host.lower() in self._hosts()

    def origin_ok(self, origin: str | None) -> bool:
        name, port = self.server.public_host, self.server.public_port
        expected = {f"https://{name}:{port}"} | ({f"https://{name}"} if port == 443 else set())
        return bool(name) and origin in expected

    def _action_ok(self, headers: Mapping[str, str]) -> bool:
        return self.origin_ok(headers.get("Origin")) and headers.get(ACTION_HEADER) == "1"

    def decide(self, *, method: str, path: str, headers: Mapping[str, str], cookie: str | None,
               media_session: str | None = None, media_token: str | None = None) -> Decision:
        """Whether one request may proceed."""
        if not self.host_ok(headers.get("Host")):
            return Decision(False, 421, "wrong host")
        login = headers.get(LOGIN_HEADER, "")
        if login not in self.server.allowed_logins:
            return Decision(False, 403, "login not allowed")
        nodes = self.server.allowed_nodes
        if nodes and headers.get("X-Forwarded-For", "").split(",")[-1].strip() not in nodes:
            return Decision(False, 403, "device not allowed")
        if path == "/pair":
            if method == "POST" and not self.origin_ok(headers.get("Origin")):
                return Decision(False, 403, "cross-origin pairing")
            return Decision(True, 200, "pairing", login)
        if self.sessions.login_for(cookie) == login:
            if method == "POST" and not self._action_ok(headers):
                return Decision(False, 403, "cross-origin action")
            return Decision(True, 200, "cookie", login)
        if method == "GET" and media_session and media_token and self.media.valid(media_token, login, media_session):
            return Decision(True, 200, "media token", login)
        return Decision(False, 401, "not paired")


@dataclass(frozen=True)
class Access:
    sessions: Sessions
    pairing: Pairing
    media: MediaTokens
    gate: Gate


def build(server: ServerSettings, state: Path, clock: Clock = time.time) -> Access:
    store = JsonStore(state)
    sessions = Sessions(store, server.cookie_days, clock)
    media = MediaTokens(store.secret("media.key"), server.media_token_seconds, clock)
    return Access(sessions=sessions, pairing=Pairing(store, sessions, server.pairing_minutes, clock),
                  media=media, gate=Gate(server, sessions, media))
