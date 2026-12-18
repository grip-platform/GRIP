#!/usr/bin/env python3
"""GRIP CCTV on the VPS: receive footage, write receipts, and raise the dead-man alarm.

Installed by scripts/install-cctv-vault.sh as /usr/local/sbin/grip-cctv-deadman
and run every 15 seconds by grip-cctv-notifier.timer as an unprivileged user. It
is one self-contained file with the standard library only, so the installed
copy cannot change when a GRIP checkout does.

Each run does three things, in order:

1. **Receive.** Every complete upload in the sftp account's ``incoming`` folder
   is hashed, moved into the store, where the upload account cannot reach it
   (so a stolen Mac's key cannot delete what already arrived), and receipted
   in ``receipts/<session>.jsonl``, which the Mac reads back.
2. **Dead-man.** The Mac's heartbeat says whether recording is armed and how
   fresh its footage is. While armed, one Slack DM (and Discord) goes out when
   the heartbeat, the camera or the footage reaching the VPS is more than 90
   seconds old, or the lid is closed; one recovery line follows. A message no
   channel accepted is kept and sent again on every run for an hour, so a
   network hiccup at the moment of the alarm cannot swallow it. If an alarm
   still goes unheard after that hour while the danger lasts, it is logged and
   raised again, with a fresh hour of retries. Every change
   between armed and STOP is announced too, so a STOP nobody expected is seen.
   Times from the Mac are only compared with other times from the Mac, and the
   VPS clock only with the heartbeat's arrival, so a clock difference between
   the two machines can neither cause nor hide an alarm.
3. **Retention**, once an hour: the store keeps 14 days or 250 GB, oldest first.

Usage: grip-cctv-deadman [run|status] [--config /etc/grip-cctv/deadman.json]
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SESSION_RE = re.compile(r"^\d{8}T\d{6}Z$")
NAME_RE = re.compile(r"^(\d{8}T\d{6}Z)__(init\.mp4|(\d{6})-(\d{13})-(\d+)\.m4s)\.age$")
HEARTBEAT = "heartbeat.json"
DEFAULT_CONFIG = Path("/etc/grip-cctv/deadman.json")
RETENTION_EVERY_S = 3600
RETRY_FOR_S = 3600  # an undelivered alarm is retried on every run for this long
ALARM_PREFIX = "GRIP CCTV DEAD-MAN:"
TOKEN_KEYS = {"slack": ("GRIP_SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN"), "discord": ("GRIP_DISCORD_TOKEN",)}


@dataclass
class Config:
    incoming: Path
    receipts: Path
    store: Path
    state: Path
    stale_seconds: int = 90
    keep_days: int = 14
    keep_gb: float = 250.0
    slack_user: str = ""
    discord_channel: str = ""
    discord_socks: str = "127.0.0.1:1081"
    credentials: Path | None = None  # an env-style file; systemd LoadCredential provides it

    @classmethod
    def load(cls, path: Path) -> "Config":
        raw = json.loads(path.read_text(encoding="utf-8"))
        for key in ("incoming", "receipts", "store", "state", "credentials"):
            if raw.get(key):
                raw[key] = Path(raw[key])
        if raw.get("credentials") is None and os.environ.get("CREDENTIALS_DIRECTORY"):
            raw["credentials"] = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "channel-env"
        return cls(**raw)


# --- receive ------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _append(path: Path, record: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def receive(cfg: Config, now_ms: int) -> int:
    """Move every complete upload into the store and receipt it. Returns how many."""
    count = 0
    for path in sorted(cfg.incoming.iterdir()):
        if path.name.startswith(".") or path.name == HEARTBEAT or not path.is_file():
            continue
        match = NAME_RE.match(path.name)
        if match is None:
            rejected = cfg.state / "rejected"
            rejected.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), rejected / path.name)
            continue
        session, original = match.group(1), match.group(2)
        digest, size = sha256_file(path), path.stat().st_size
        target = cfg.store / session / f"{original}.age"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), target)
        _append(cfg.receipts / f"{session}.jsonl",
                {"name": path.name, "sha256": digest, "bytes": size, "stored_ms": now_ms})
        count += 1
    return count


def newest_stored_end_ms(store: Path) -> int | None:
    """The end time of the newest stored segment, from its name (the Mac's clock)."""
    if not store.is_dir():
        return None
    for session in sorted((p for p in store.iterdir() if SESSION_RE.match(p.name)), reverse=True):
        ends = [int(m.group(1)) + int(m.group(2)) for m in
                (re.match(r"^\d{6}-(\d{13})-(\d+)\.m4s\.age$", f.name) for f in session.iterdir()) if m]
        if ends:
            return max(ends)
    return None


# --- the dead-man -------------------------------------------------------------
@dataclass
class Verdict:
    armed: bool | None  # None before the first heartbeat
    reasons: list[str] = field(default_factory=list)
    lid_closed: bool = False


def _lag_s(later_ms: int | None, earlier_ms: int | None) -> float:
    if later_ms is None or earlier_ms is None:
        return float("inf")
    return (later_ms - earlier_ms) / 1000


def judge(beat: dict | None, arrived_s: float | None, stored_end_ms: int | None, now_s: float,
          stale_s: int) -> Verdict:
    """What the heartbeat and the store say. Pure: no clock, no files."""
    if beat is None or arrived_s is None:
        return Verdict(armed=None)
    armed = bool(beat.get("armed"))
    verdict = Verdict(armed=armed, lid_closed=beat.get("lid") == "closed")
    if not armed:
        return verdict
    sent_ms = beat.get("sent_ms")
    heard_s = now_s - arrived_s
    if heard_s > stale_s:
        verdict.reasons.append(f"no heartbeat from the Mac for {heard_s:.0f} s")
        return verdict
    capture = _lag_s(sent_ms, beat.get("newest_segment_ms"))
    if capture > stale_s:
        verdict.reasons.append("the camera has written no footage" + (f" for {capture:.0f} s" if capture != float("inf") else ""))
    stored = _lag_s(sent_ms, stored_end_ms)
    if stored > stale_s:
        verdict.reasons.append("no footage has reached the VPS" + (f" for {stored:.0f} s" if stored != float("inf") else ""))
    return verdict


def read_heartbeat(incoming: Path) -> tuple[dict | None, float | None]:
    path = incoming / HEARTBEAT
    try:
        return json.loads(path.read_text(encoding="utf-8")), path.stat().st_mtime
    except (OSError, ValueError):
        return None, None


def _arming(previous: dict, verdict: Verdict) -> list[str]:
    was = previous.get("armed")
    if verdict.armed is None or was is None or verdict.armed == was:
        return []
    return ["GRIP CCTV: recording is back ON." if verdict.armed else
            "GRIP CCTV: STOP engaged on the attic Mac - recording is OFF."]


def _alarm(previous: dict, verdict: Verdict) -> list[str]:
    was, now = previous.get("alarm", False), bool(verdict.reasons)
    if now and not was:
        return [f"{ALARM_PREFIX} the attic Mac has gone quiet - " + "; ".join(verdict.reasons) + "."]
    if was and not now and verdict.armed is not False:
        return ["GRIP CCTV: the attic Mac is back - footage is arriving again."]
    return []


def _lid(previous: dict, verdict: Verdict) -> list[str]:
    was, now = previous.get("lid", False), bool(verdict.armed and verdict.lid_closed)
    if now and not was:
        return ["GRIP CCTV: the attic Mac's lid is closed - the camera is covered and the microphone is off."]
    if was and not now and verdict.armed:
        return ["GRIP CCTV: the attic Mac's lid is open again."]
    return []


def transitions(previous: dict, verdict: Verdict) -> list[str]:
    """The messages a change of state calls for; the same state twice says nothing."""
    return _arming(previous, verdict) + _alarm(previous, verdict) + _lid(previous, verdict)


# --- sending ------------------------------------------------------------------
def read_credentials(path: Path | None) -> dict[str, str]:
    """Only the keys this program needs, from an env-style KEY=VALUE file."""
    if path is None or not path.exists():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("'\"")
    found = {}
    for name, keys in TOKEN_KEYS.items():
        token = next((values[k] for k in keys if values.get(k)), "")
        if token:
            found[name] = token
    if values.get("GRIP_DISCORD_CHANNEL"):
        found["discord_channel"] = values["GRIP_DISCORD_CHANNEL"]
    return found


def send_slack(token: str, user: str, text: str) -> bool:
    def call(api: str, body: dict) -> dict:
        req = urllib.request.Request(f"https://slack.com/api/{api}", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    try:
        opened = call("conversations.open", {"users": user})
        channel = opened.get("channel", {}).get("id")
        return bool(channel) and bool(call("chat.postMessage", {"channel": channel, "text": text}).get("ok"))
    except (OSError, ValueError):
        return False


def send_discord(token: str, channel: str, socks: str, text: str) -> bool:
    argv = ["curl", "-s", "-m", "15", "--socks5-hostname", socks, "-X", "POST",
            "-H", f"Authorization: Bot {token}", "-H", "Content-Type: application/json",
            "-d", json.dumps({"content": text}), f"https://discord.com/api/v10/channels/{channel}/messages"]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        return bool(json.loads(done.stdout or "{}").get("id"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def make_sender(cfg: Config) -> Callable[[str], dict]:
    def send(text: str) -> dict:
        creds = read_credentials(cfg.credentials)
        result = {"slack": False, "discord": False}
        if creds.get("slack") and cfg.slack_user:
            result["slack"] = send_slack(creds["slack"], cfg.slack_user, text)
        channel = cfg.discord_channel or creds.get("discord_channel", "")
        if creds.get("discord") and channel:
            result["discord"] = send_discord(creds["discord"], channel, cfg.discord_socks, text)
        return result
    return send


# --- retention ----------------------------------------------------------------
def _session_age_days(session: str, now_s: float) -> float:
    started = calendar.timegm(time.strptime(session, "%Y%m%dT%H%M%SZ"))  # the name is UTC
    return (now_s - started) / 86_400


def _size(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())


def retention(cfg: Config, now_s: float) -> list[str]:
    """Delete whole sessions, oldest first, past keep_days or past keep_gb in total."""
    if not cfg.store.is_dir():
        return []
    sessions = sorted(p for p in cfg.store.iterdir() if p.is_dir() and SESSION_RE.match(p.name))
    sizes = {p.name: _size(p) for p in sessions}
    total, cap, removed = sum(sizes.values()), int(cfg.keep_gb * 1e9), []
    for folder in sessions[:-1]:  # the newest session is never removed
        if _session_age_days(folder.name, now_s) <= cfg.keep_days and total <= cap:
            break
        shutil.rmtree(folder)
        (cfg.receipts / f"{folder.name}.jsonl").unlink(missing_ok=True)
        total -= sizes[folder.name]
        removed.append(folder.name)
    return removed


# --- one run --------------------------------------------------------------------
def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def deliver(messages: list[dict], send: Callable[[str], dict], now_s: float) -> tuple[list, list, list]:
    """Send each message: (delivered, still pending, given up).

    A message counts as delivered when any channel accepted it. One that no
    channel accepted is kept for the next run, until it is RETRY_FOR_S old.
    """
    delivered, pending, expired = [], [], []
    for message in messages:
        result = send(message["text"])
        if any(result.values()):
            delivered.append({**message, **result})
        elif now_s - message["first_s"] < RETRY_FOR_S:
            pending.append(message)
        else:
            expired.append(message)
    return delivered, pending, expired


def run_once(cfg: Config, send: Callable[[str], dict], now_s: float | None = None) -> dict:
    now_s = time.time() if now_s is None else now_s
    cfg.state.mkdir(parents=True, exist_ok=True)
    received = receive(cfg, int(now_s * 1000))
    beat, arrived = read_heartbeat(cfg.incoming)
    verdict = judge(beat, arrived, newest_stored_end_ms(cfg.store), now_s, cfg.stale_seconds)
    state_path = cfg.state / "deadman.json"
    previous = _load_state(state_path)
    queued = previous.get("pending", []) + [{"text": t, "first_s": now_s} for t in transitions(previous, verdict)]
    sent, pending, expired = deliver(queued, send, now_s)
    for message in expired:  # giving up is never silent: the journal keeps every message no channel took
        print(json.dumps({"gave_up_after_s": RETRY_FOR_S, "text": message["text"]}), file=sys.stderr, flush=True)
    # An alarm nobody heard is not over. If its message expired while the danger lasts, the alarm is
    # recorded as not yet raised, so the next run raises it again with a fresh hour of retries.
    alarm_unheard = any(m["text"].startswith(ALARM_PREFIX) for m in expired) and bool(verdict.reasons)
    removed: list[str] = []
    if now_s - previous.get("retention_s", 0) >= RETENTION_EVERY_S:
        removed = retention(cfg, now_s)
        previous["retention_s"] = now_s
    state = {"armed": verdict.armed, "alarm": bool(verdict.reasons) and not alarm_unheard, "reasons": verdict.reasons,
             "lid": bool(verdict.armed and verdict.lid_closed), "checked_s": now_s,
             "retention_s": previous.get("retention_s", 0), "last_sent": sent or previous.get("last_sent", []),
             "pending": pending, "expired": expired or previous.get("expired", []),
             "can_send": sorted(k for k in read_credentials(cfg.credentials) if k in TOKEN_KEYS)}
    tmp = state_path.with_name(".deadman.json.tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, state_path)
    return {"received": received, "sent": sent, "removed": removed, **state}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="grip-cctv-deadman")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "status"])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = ap.parse_args(argv)
    cfg = Config.load(args.config)
    if args.command == "status":
        print(json.dumps(_load_state(cfg.state / "deadman.json"), indent=1))
        return 0
    result = run_once(cfg, make_sender(cfg))
    if result["received"] or result["sent"] or result["removed"] or result["pending"]:
        keys = ("received", "sent", "pending", "removed", "alarm", "reasons")
        print(json.dumps({k: result[k] for k in keys}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
