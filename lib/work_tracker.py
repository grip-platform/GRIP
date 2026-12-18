from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable, Mapping

try:
    from _compat import fcntl  # POSIX fcntl, or the LockFileEx lock on Windows
except ImportError:  # imported as lib.work_tracker, so lib/ is not itself on sys.path
    from lib._compat import fcntl

STATES = ("not_started", "in_progress", "done", "reviewed", "merged", "public")
CLOSED = "closed"
# The tokens lib/agora_verdict_router.parse_verdict returns, plus the spaced form a
# verdict comment displays, so either spelling of a deferral counts as reviewed.
REVIEW_VERDICTS = frozenset({"MERGE", "PASS", "DEFER_CHANGES", "DEFER CHANGES"})
KINDS = ("issue", "pr", "branch", "manual")
LABELS = {
    "not_started": "No linked work seen",
    "in_progress": "In progress",
    "done": "Done",
    "reviewed": "Reviewed",
    "merged": "Merged",
    "public": "Public",
    "closed": "Closed",
}
_last_skipped: dict[str, int] = {}


@dataclass(frozen=True)
class Evidence:
    issue_number: int | None = None
    issue_state: str | None = None
    issue_closed_reason: str | None = None
    branch: str | None = None
    on_github_ref: bool = False
    commits_ahead: int = 0
    dirty_files: int = 0
    untracked_files: int = 0
    pr_number: int | None = None
    pr_state: str | None = None
    pr_draft: bool = False
    head_sha: str | None = None
    agora_verdict: str | None = None
    agora_head_sha: str | None = None
    agora_comment_id: int | None = None
    agora_seats: int = 0
    merge_sha: str | None = None
    public_url: str | None = None
    probe_ok: bool | None = None
    probe_reason: str | None = None
    checks_red: bool = False
    conflicted: bool = False
    manual: bool = False


def _line(value: str) -> str:
    return " ".join(value.split())


def derive_state(evidence: Evidence) -> tuple[str, str]:
    e = evidence
    pr = "pr" if e.pr_number is None else f"pr #{e.pr_number}"
    if e.pr_state == "merged":
        if e.public_url and e.probe_ok is True:
            sha = f" {e.merge_sha[:7]}" if e.merge_sha else ""
            return "public", f"{pr} merged{sha}, probe ok"
        if e.public_url:
            reason = _line(e.probe_reason or "") or "no probe yet"
            return "merged", f"not public: {reason}"
        if e.merge_sha:
            return "merged", f"{pr} merged {e.merge_sha[:7]}"
        return "merged", f"{pr} merged, no merge commit recorded"

    if e.pr_state == "open":
        if not e.pr_draft:
            if (e.agora_verdict in REVIEW_VERDICTS and e.agora_seats >= 2
                    and e.head_sha and e.head_sha == e.agora_head_sha):
                return "reviewed", (
                    f"{pr} open, AGORA {e.agora_verdict} on head {e.head_sha[:7]}, "
                    f"{e.agora_seats} seats"
                )
            return "done", f"{pr} open, ready for review"
        return "in_progress", f"{pr} open, draft"

    if e.commits_ahead > 0 or e.dirty_files > 0 or e.untracked_files > 0:
        prefix = f"branch {_line(e.branch)}" if e.branch else "detached worktree"
        return "in_progress", (
            f"{prefix}, {e.commits_ahead} ahead, "
            f"{e.dirty_files} dirty, {e.untracked_files} untracked"
        )
    if e.pr_state == "closed":
        return CLOSED, f"{pr} closed"
    if e.issue_state == "closed" and e.pr_number is None and e.pr_state is None:
        issue = "issue" if e.issue_number is None else f"issue #{e.issue_number}"
        reason = f" ({_line(e.issue_closed_reason)})" if e.issue_closed_reason else ""
        return CLOSED, f"{issue} closed{reason}, no pull request"
    return "not_started", "no linked branch or pull request seen"


def flags(evidence: Evidence) -> set[str]:
    e = evidence
    result = set()
    if (e.commits_ahead > 0 and not e.on_github_ref) or e.dirty_files > 0 or e.untracked_files > 0:
        result.add("mac_only")
    if e.checks_red or e.conflicted:
        result.add("stuck")
    return result


@dataclass(frozen=True)
class Card:
    id: str
    title: str
    kind: str
    evidence: Evidence
    state: str
    reason: str
    flags: frozenset[str]
    updated_at: str


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Expected a datetime or ISO timestamp")
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _card(id: str, title: str, kind: str, evidence: Evidence, updated_at: str) -> Card:
    if kind not in KINDS:
        raise ValueError(f"Unknown kind {kind!r}")
    state, reason = derive_state(evidence)
    return Card(id, title, kind, evidence, state, reason, frozenset(flags(evidence)), updated_at)


def make_card(id: str, title: str, kind: str, evidence: Evidence, now: datetime) -> Card:
    return _card(id, title, kind, evidence, _utc(now).isoformat())


def _values(cards: Iterable[Card] | Mapping[str, Card]) -> Iterable[Card]:
    return cards.values() if isinstance(cards, Mapping) else cards


def moved(previous_cards, cards) -> list[str]:
    previous = {c.id: (c.state, c.flags) for c in _values(previous_cards)}
    return list(dict.fromkeys(
        c.id for c in _values(cards) if previous.get(c.id) != (c.state, c.flags)
    ))


def link(cards: Iterable[Card]) -> list[Card]:
    result = list(cards)
    targets = {}
    for kind in ("pr", "branch"):
        for index, card in enumerate(result):
            if card.kind == kind and card.evidence.issue_number is not None:
                targets.setdefault(card.evidence.issue_number, index)

    dropped = set()
    for index, card in enumerate(result):
        issue = card.evidence
        if card.kind != "issue" or issue.issue_number not in targets:
            continue
        target_index = targets[issue.issue_number]
        target = result[target_index]
        changes = {
            name: getattr(issue, name)
            for name in ("issue_state", "issue_closed_reason")
            if getattr(target.evidence, name) is None
        }
        evidence = replace(target.evidence, **changes)
        state, reason = derive_state(evidence)
        result[target_index] = replace(
            target, evidence=evidence, state=state, reason=reason, flags=frozenset(flags(evidence))
        )
        dropped.add(index)
    return [card for index, card in enumerate(result) if index not in dropped]


def _append(path: Path, records: Iterable[dict]) -> None:
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    mode = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, mode, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        payload = "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in records).encode()
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            remaining = memoryview(payload)
            while remaining:
                written = os.write(fd, remaining)
                if not written:
                    raise OSError("No progress appending tracker records")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _records(path: Path) -> Iterable[dict | None]:
    """Yield None for each unusable nonblank line."""
    try:
        stream = path.open(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    with stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else None


def append_cards(dir: str | Path, cards: Iterable[Card]) -> None:
    _append(Path(dir) / "cards.jsonl", (
        {**asdict(card), "flags": sorted(card.flags)} for card in cards
    ))


def last_skipped(dir: str | Path) -> int:
    """Unusable lines that this process's last load_latest(dir) skipped; never stored."""
    return _last_skipped.get(str(Path(dir)), 0)


def load_latest(dir: str | Path) -> dict[str, Card]:
    latest = {}
    skipped = 0
    known = {field.name for field in fields(Evidence)}
    for row in _records(Path(dir) / "cards.jsonl"):
        if row is None:
            skipped += 1
            continue
        key, kind, data = row.get("id"), row.get("kind"), row.get("evidence")
        if not isinstance(key, str) or kind not in KINDS or not isinstance(data, dict):
            skipped += 1
            continue
        evidence = Evidence(**{k: v for k, v in data.items() if k in known})
        try:
            latest[key] = _card(key, row.get("title", ""), kind, evidence, row.get("updated_at", ""))
        except (TypeError, AttributeError):
            # A malformed evidence value must not hide earlier valid records.
            skipped += 1
    _last_skipped[str(Path(dir))] = skipped
    return latest


def append_scan(dir: str | Path, scanned_at: datetime | str, cards: Iterable[Card]) -> None:
    timestamp = _utc(scanned_at).isoformat()
    cards = list(_values(cards))
    record = {"scanned_at": timestamp, "card_count": len(cards)}
    append_cards(dir, cards)
    _append(Path(dir) / "scans.jsonl", [record])


def load_last_scan(dir: str | Path) -> dict | None:
    last = None
    for row in _records(Path(dir) / "scans.jsonl"):
        if row is None:
            continue
        count = row.get("card_count")
        if type(count) is not int or count < 0:
            continue
        try:
            timestamp = _utc(row.get("scanned_at"))
        except (ValueError, OverflowError):
            continue
        last = {"scanned_at": timestamp.isoformat(), "card_count": count}
    return last


def is_stale(scanned_at: datetime | str | None, now: datetime, interval_s: float) -> bool:
    try:
        scanned = _utc(scanned_at)
    except (ValueError, OverflowError):
        return True
    return (_utc(now) - scanned).total_seconds() > 2 * interval_s
