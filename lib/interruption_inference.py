"""Observation-only interruption inference shared by Claude Code and OpenCode.

The reducer answers whether a fresh, tagged observation would justify an
interruption. It never answers whether a human is present: that field is always
``unknown``. The pending-question store, not response recency, owns question
resolution. Events contain identifiers and times only, never message content.

Phase A has no delivery worker and no live alert sender. Every alert is a
side-effect-free dry run with a stable deduplication key.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
from pathlib import Path

from lib.claude_dir import get_claude_dir
from lib.infinite_cycle_state import marker_path, read_json, stop_time, write_json
from lib.pending_question import Pending, PendingReader

SCHEMA = "grip.infer/v1"
EVENT = "session.idle"
OBSERVATION_TTL_SECONDS = 300.0
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _valid_id(value: object, *, optional: bool = False) -> bool:
    if optional and value is None:
        return True
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _base(base: Path | str | None) -> Path:
    return Path(base) if base is not None else get_claude_dir()


def _unknown(session_id: str | None, reason: str) -> dict:
    return {
        "schema": SCHEMA,
        "session_id": session_id,
        "operator_presence": "unknown",
        "observation": {"status": "unknown", "reason": reason},
        "incident": {"status": "unknown", "question_id": None},
        "interruption": {
            "decision": "unknown",
            "would_interrupt": None,
            "reason": reason,
        },
        "alert": {"mode": "dry-run", "delivery": "disabled", "dedup_key": None},
    }


def _validated_tag(tag: dict, *, now: float) -> dict | None:
    """The infer tag's fields, or ``None`` when any shape or freshness check fails.

    Pulled out of ``reduce_observation`` so the caller's own branching stays
    readable: this is one failure mode (an invalid tag), not five.
    """
    observed_at = tag.get("observed_at")
    event_id = tag.get("event_id")
    question_id = tag.get("question_id")
    source = tag.get("source")
    valid_time = (
        isinstance(observed_at, (int, float))
        and not isinstance(observed_at, bool)
        and math.isfinite(observed_at)
        and 0 <= observed_at <= now
    )
    if (
        tag.get("event") != EVENT
        or not _valid_id(event_id)
        or not _valid_id(source)
        or not _valid_id(question_id, optional=True)
        or not valid_time
    ):
        return None
    return {
        "observed_at": float(observed_at),
        "event_id": event_id,
        "question_id": question_id,
        "source": source,
    }


def _question_incident(question: Pending, *, now: float) -> str:
    """Which of the four states a pending question is in right now."""
    if question.answered_at is not None:
        return "answered"
    if question.withdrawn_at is not None:
        return "withdrawn"
    if question.is_expired(now):
        return "expired"
    return "open"


def reduce_observation(
    marker: dict | None,
    question: Pending | None,
    *,
    now: float,
    busy: bool = False,
    afk: bool = False,
    observation_error: str | None = None,
) -> dict:
    """Reduce one observation and its pending question without any I/O.

    Stale, future, malformed and absent observations all leave the interruption
    verdict unknown. Only an open, unexpired question tagged by a fresh event
    can earn ``would_notify``. Explicit busy and AFK declarations hold it.
    """
    session_id = marker.get("session_id") if isinstance(marker, dict) else None
    if not _valid_id(session_id):
        session_id = None
    result = _unknown(session_id, observation_error or "missing-observation")
    if observation_error is not None or not isinstance(marker, dict):
        return result

    tag = marker.get("infer")
    if not isinstance(tag, dict):
        result["observation"] = {"status": "malformed", "reason": "missing-infer-tag"}
        result["interruption"]["reason"] = "missing-infer-tag"
        return result

    fields = _validated_tag(tag, now=now)
    if fields is None:
        result["observation"] = {"status": "malformed", "reason": "invalid-infer-tag"}
        result["interruption"]["reason"] = "invalid-infer-tag"
        return result
    observed_at = fields["observed_at"]
    event_id = fields["event_id"]
    question_id = fields["question_id"]
    source = fields["source"]

    age = max(0.0, now - observed_at)
    observation = {
        "status": "fresh" if age <= OBSERVATION_TTL_SECONDS else "stale",
        "event": EVENT,
        "event_id": event_id,
        "observed_at": observed_at,
        "age_seconds": round(age, 3),
        "source": source,
    }
    result["observation"] = observation
    result["incident"]["question_id"] = question_id
    if age > OBSERVATION_TTL_SECONDS:
        result["interruption"]["reason"] = "stale-observation"
        return result

    dedup_key = None
    if question_id:
        dedup_key = hashlib.sha256(
            f"{session_id or ''}\0{question_id}".encode("utf-8")
        ).hexdigest()[:24]
    result["alert"]["dedup_key"] = dedup_key

    if question_id is None:
        result["interruption"] = {
            "decision": "none",
            "would_interrupt": False,
            "reason": "no-tagged-question",
        }
        return result
    if question is None:
        result["interruption"]["reason"] = "question-not-found"
        return result
    if question.session_id != session_id:
        result["interruption"]["reason"] = "question-session-mismatch"
        return result

    incident = _question_incident(question, now=now)
    result["incident"]["status"] = incident
    if incident != "open":
        result["interruption"] = {
            "decision": "none",
            "would_interrupt": False,
            "reason": f"question-{incident}",
        }
        return result
    if busy or afk:
        reason = "busy-mode" if busy else "afk-mode"
        result["interruption"] = {
            "decision": "hold",
            "would_interrupt": False,
            "reason": reason,
        }
        return result

    result["interruption"] = {
        "decision": "would_notify",
        "would_interrupt": True,
        "reason": "live-pending-question",
    }
    return result


def _invalid_record_inputs(
    session_id: str,
    source: str,
    event_id: str,
    observed_at: float | None,
    question_id: str | None,
    response_id: str | None,
) -> dict | None:
    """The identifier/shape checks ``record_session_idle`` needs before it may
    touch the marker file, or ``None`` when every argument is well-formed.

    Never normalises ``observed_at`` itself -- the caller still does that --
    so this stays a pure predicate over the arguments it was given.
    """
    if observed_at is not None and (
        isinstance(observed_at, bool) or not isinstance(observed_at, (int, float))
    ):
        return {"accepted": False, "status": "invalid", "reason": "invalid-observed-at"}
    if not _valid_id(session_id) or not _valid_id(source) or not _valid_id(event_id):
        return {"accepted": False, "status": "invalid", "reason": "invalid-identifier"}
    if not _valid_id(question_id, optional=True) or not _valid_id(response_id, optional=True):
        return {"accepted": False, "status": "invalid", "reason": "invalid-identifier"}
    return None


def _previous_tag_verdict(
    previous: object, tag: dict, *, event_id: str, observed_at: float,
) -> dict | None:
    """The early-return result for a reused, out-of-order or same-time event
    against the marker's existing ``infer`` tag, or ``None`` to write ``tag``.
    """
    if isinstance(previous, dict) and previous.get("event_id") == event_id:
        if previous == tag:
            return {"accepted": True, "status": "duplicate", "event_id": event_id}
        return {"accepted": False, "status": "conflict", "reason": "event-id-reused"}
    if isinstance(previous, dict):
        previous_at = previous.get("observed_at")
        if isinstance(previous_at, (int, float)) and not isinstance(previous_at, bool):
            if observed_at < previous_at:
                return {"accepted": True, "status": "out-of-order", "event_id": event_id}
            if observed_at == previous_at:
                return {"accepted": False, "status": "conflict", "reason": "same-time-event"}
    return None


def record_session_idle(
    session_id: str,
    *,
    source: str,
    event_id: str | None = None,
    observed_at: float | None = None,
    question_id: str | None = None,
    response_id: str | None = None,
    base: Path | str | None = None,
) -> dict:
    """Atomically tag the shared Stop marker, preserving every existing field.

    Identical event ids are idempotent. Older events and conflicting reuse of an
    event id never replace the current observation. The return value describes
    the outcome; validation and I/O failures do not escape into a harness hook.
    """
    try:
        event_id = event_id or uuid.uuid4().hex
        invalid = _invalid_record_inputs(
            session_id, source, event_id, observed_at, question_id, response_id,
        )
        if invalid is not None:
            return invalid
        observed_at = time.time() if observed_at is None else float(observed_at)
        if not math.isfinite(observed_at) or observed_at < 0 or observed_at > time.time() + 1:
            return {"accepted": False, "status": "invalid", "reason": "invalid-observed-at"}

        path = marker_path(base=_base(base), sid=session_id)
        tag = {
            "v": 1,
            "event": EVENT,
            "event_id": event_id,
            "source": source,
            "observed_at": observed_at,
            "question_id": question_id,
            "response_id": response_id,
        }
        from lib.file_lock import FileLock

        with FileLock(path, sidecar=True, timeout=2):
            current = read_json(path)
            if current is None and path.exists():
                return {"accepted": False, "status": "error", "reason": "unreadable-marker"}
            current = dict(current or {})
            verdict = _previous_tag_verdict(
                current.get("infer"), tag, event_id=event_id, observed_at=observed_at,
            )
            if verdict is not None:
                return verdict

            current["session_id"] = session_id
            current["infer"] = tag
            previous_stop = stop_time(current)
            current["last_stop_at"] = max(previous_stop or observed_at, observed_at)
            current.setdefault("pid", os.getpid())
            write_json(path, current)
        return {"accepted": True, "status": "recorded", "event_id": event_id}
    except Exception as exc:
        return {"accepted": False, "status": "error", "reason": type(exc).__name__}


def status(
    session_id: str,
    *,
    base: Path | str | None = None,
    now: float | None = None,
) -> dict:
    """Read one session's current dry-run verdict, failing closed to ``unknown``."""
    now = time.time() if now is None else now
    if not _valid_id(session_id):
        return _unknown(None, "invalid-session-id")
    try:
        root = _base(base)
        path = marker_path(base=root, sid=session_id)
        marker = read_json(path)
        error = None if marker is not None else ("malformed" if path.exists() else "missing")
        question = None
        if isinstance(marker, dict) and isinstance(marker.get("infer"), dict):
            question_id = marker["infer"].get("question_id")
            if _valid_id(question_id):
                question = PendingReader(root / "state" / "pending-questions.json").question(question_id)
        try:
            from lib.session_mode import is_active
            busy = is_active("busy", now=_datetime(now), claude_dir=root)
        except Exception:
            busy = False
        try:
            # afk_remaining_seconds() takes no arguments: it always reads the
            # real get_claude_dir(), not `root`. A `base`-scoped status() call
            # (as the test suite uses) therefore sees the live AFK marker, not
            # a synthetic one -- the same scoping gap the AFK reader has had
            # since before this module existed (GRIP#6708).
            from lib.answer_watcher import afk_remaining_seconds
            afk = afk_remaining_seconds() is not None
        except Exception:
            afk = False
        return reduce_observation(
            marker, question, now=now, busy=busy, afk=afk, observation_error=error
        )
    except Exception as exc:
        return _unknown(session_id, type(exc).__name__)


def _datetime(epoch: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _event_from_payload(payload: dict, *, base: Path | str | None = None) -> dict:
    """Record only the allowlisted metadata; all content fields are discarded."""
    if payload.get("event") != EVENT:
        return {"accepted": False, "status": "invalid", "reason": "unknown-event"}
    required = ("session_id", "source", "event_id", "observed_at")
    if any(payload.get(field) is None for field in required):
        return {"accepted": False, "status": "invalid", "reason": "missing-field"}
    return record_session_idle(
        payload.get("session_id"),
        source=payload.get("source"),
        event_id=payload.get("event_id"),
        observed_at=payload.get("observed_at"),
        question_id=payload.get("question_id"),
        response_id=payload.get("response_id"),
        base=base,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI backend for ``bin/grip-infer``. Malformed input stays fail-open."""
    import argparse

    parser = argparse.ArgumentParser(prog="grip-infer")
    sub = parser.add_subparsers(dest="command", required=True)
    event = sub.add_parser("event", help="record one metadata-only JSON event from stdin")
    event.add_argument("--base", default=None, help=argparse.SUPPRESS)
    stat = sub.add_parser("status", help="print one session's observation-only verdict")
    stat.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID")
                      or os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("OPENCODE_SESSION_ID"))
    stat.add_argument("--base", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command == "event":
        try:
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict):
                raise ValueError("event must be a JSON object")
            result = _event_from_payload(payload, base=args.base)
        except Exception as exc:
            result = {"accepted": False, "status": "invalid", "reason": type(exc).__name__}
    else:
        result = status(args.session or "", base=args.base)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
