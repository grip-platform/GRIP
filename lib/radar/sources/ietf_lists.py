"""The IETF list watch: new RATS and SCITT working-group mail in the operator's mailbox.

Reads the Workspace mailbox through ``lib/grasp_google`` (the ``gog`` binary with
``--readonly --gmail-no-send --no-input`` pinned in its one argv builder), the same
read-only route as ``mail_replies``, so this source can never send, reply or open a
link. It complements ``ietf``, which reads the public RATS archive over HTTP: this
one also covers SCITT, and it needs the operator to be subscribed to both lists.

gog's search is thread-level (see ``mail_replies``). Every thread the search
returns is read on every tick, because gog dates a thread only to the minute: a
date comparison would miss a second reply in the same minute, and a reply
delivered late under an older date (Codex on GRIP#10366). The search window bounds
the cost at ``max_results`` thread reads a tick, and a tick whose search comes
back full says so in its log.

The search reads the whole mailbox (``in:anywhere``), because Gmail's plain search
leaves Spam and Trash out and Gmail files list mail as spam: on 2026-12-15 the
seven-day window held 47 threads without them and 61 with them. A message that
sits in Spam or Trash carries that in ``place``, and its alert line says so,
because the operator will not find it in his inbox. An unsent draft is not a
post: it is left out of the digest, it never alerts, and it does not make a
thread the operator's.

A new message alerts at once when its subject or opening lines name one of the
terms, or when it lands in a thread the operator wrote in. A term written all in
capitals (``GRASP``) matches only in capitals, so the English verb "grasp" stays
quiet; any other term matches in any case, and every term matches whole words
only. The terms are ``DEFAULT_TERMS`` plus ``ietf.extra_terms`` and
``ietf_lists.extra_terms`` from the local config file, where a person's name goes.
The first run records what is there and alerts on none of it, and a message older
than the window that this source never saw (the history of a dormant thread that
wakes up) is recorded without an alert. Only threads that
hold a real list post count: the list tags every post it relays ("[SCITT] ..."),
and its welcome and confirmation mail carries no tag, so those threads, and the
operator's replies to them, are ignored.

Emphasis. ``ietf_lists.emphasis`` in the local config file is a list of rules for
work that is reported before everything else. A rule has a ``label``, an optional
``sender`` name and a list ``all`` of terms; a message meets it when that sender
wrote it and every term is in its subject or opening lines. Such a message alerts
even when it names no other term, its alert line opens with the label, and its
digest entry carries the label in ``emphasis``. In one tick the emphasised
alerts go out before the others. A rule with no label, or with neither a sender
nor a term, is dropped, so no rule can emphasise every message. A rule with a
field of the wrong shape is dropped whole, never run with fewer terms than it
was written with, and the tick's log counts the dropped rules.

Every message in the window is also kept in the slice's ``digest``: list, subject,
sender name, date and the opening lines, with ``relevant`` set when it would alert.
Sender addresses are never stored. A message with no readable date still alerts
but stays out of the digest, because it could never age out of the window. The
``ietf-list-monitor`` agent reads that
digest from ``state/radar/state.json`` with Read as its only tool, so text from a
public list never reaches a process that can run a command
(``rules/untrusted-content-capability-lock.md``).
"""
from __future__ import annotations

import email.utils
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from ..digest import merge_recent
from ..model import Result, change
from ..schedule import iso, parse_iso
from ..state import cap
from .mail_replies import FIXTURE_SELF, classify, parse_mail_date, strip_re

NAME = "ietf_lists"
DEFAULT_LISTS = ("rats", "scitt")
DEFAULT_TERMS = ("tmif", "GRASP", "cryptographic causation", "codetonight")
DEFAULT_WINDOW_DAYS = 7
DEFAULT_MAX_THREADS = 100   # the window held 61 threads on 2026-12-15, Spam and Trash included
PLACES = (("SPAM", "Spam"), ("TRASH", "Trash"))   # Gmail's label, and the word the alert line uses
DIGEST_CAP = 150
EXCERPT_CHARS = 600
DMARC_DOMAIN = "dmarc.ietf.org"   # IETF lists encode the original address with =40 in the local part.

_TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9-]+)\]\s*")
_WROTE_LINE_RE = re.compile(r"^On .{0,200}wrote:$")
_WROTE_INLINE_RE = re.compile(r"\sOn [A-Z][a-z]{2},? .{0,160}?wrote:")


@dataclass
class ListDeps:
    """The I/O one ``collect()`` needs, injected, shaped as in ``mail_replies.MailDeps``."""

    search: Callable[[str, str, int], list[dict]]
    thread: Callable[[str, str], dict]
    self_addresses: Callable[[], set[str]]
    errors: tuple[type[BaseException], ...] = (RuntimeError, OSError, ValueError)


def settings(config: dict) -> dict:
    """This source's config with its defaults filled in; no key is required."""
    cfg = dict(config.get(NAME) or {})
    extra = tuple((config.get("ietf") or {}).get("extra_terms", ())) + tuple(cfg.get("extra_terms", ()))
    cfg["all_terms"] = tuple(cfg.get("terms", DEFAULT_TERMS)) + extra
    cfg["emphasis_rules"] = emphasis_rules(cfg.get("emphasis"))
    cfg["emphasis_dropped"] = dropped_rules(cfg.get("emphasis"), cfg["emphasis_rules"])
    cfg.setdefault("lists", list(DEFAULT_LISTS))
    cfg.setdefault("window_days", DEFAULT_WINDOW_DAYS)
    cfg.setdefault("account", "work")
    cfg.setdefault("max_results", DEFAULT_MAX_THREADS)
    return cfg


def query(cfg: dict) -> str:
    """The whole mailbox: ``in:anywhere`` also reads Spam and Trash, which Gmail's
    plain search leaves out."""
    lists = " OR ".join(f"list:{name}.ietf.org" for name in cfg["lists"])
    return f"in:anywhere ({lists}) newer_than:{int(cfg['window_days'])}d"


def labels_of(message: dict) -> set[str]:
    raw = message.get("labels")
    return {str(label).upper() for label in raw} if isinstance(raw, (list, tuple)) else set()


def place(message: dict) -> str | None:
    """Where Gmail filed a message that the operator will not see in his inbox:
    "Spam", "Trash", or None for anywhere else."""
    held = labels_of(message)
    return next((name for label, name in PLACES if label in held), None)


def is_draft(message: dict) -> bool:
    return "DRAFT" in labels_of(message)


def matched_term(text: str, terms) -> str | None:
    for term in terms:
        head = r"(?<!\w)" if term[:1].isalnum() else ""
        tail = r"(?!\w)" if term[-1:].isalnum() else ""
        flags = 0 if term.isupper() else re.IGNORECASE
        if re.search(head + re.escape(term) + tail, text, flags):
            return term
    return None


def _terms(raw) -> tuple[str, ...] | None:
    """A rule's terms, from one string or a list of strings. None for any other
    shape, so a rule never runs with fewer terms than it was written with."""
    items = [raw] if isinstance(raw, str) else [] if raw is None else raw
    if not isinstance(items, (list, tuple)) or not all(isinstance(term, str) and term.strip() for term in items):
        return None
    return tuple(term.strip() for term in items)


def _rule(raw) -> dict | None:
    """One emphasis rule with its fields cleaned. None when a field has the wrong
    shape, the label is empty, or the rule names neither a sender nor a term: a
    rule is kept whole or dropped whole, and a bad one never stops the tick."""
    if not isinstance(raw, dict):
        return None
    label, terms = raw.get("label"), _terms(raw.get("all"))
    sender = "" if raw.get("sender") is None else raw["sender"]
    if not isinstance(label, str) or not isinstance(sender, str) or terms is None:
        return None
    rule = {"label": label.strip(), "sender": sender.strip(), "all": terms}
    return rule if rule["label"] and (rule["sender"] or rule["all"]) else None


def emphasis_rules(raw_rules) -> tuple[dict, ...]:
    rules = raw_rules if isinstance(raw_rules, (list, tuple)) else ()
    return tuple(rule for rule in map(_rule, rules) if rule)


def dropped_rules(raw_rules, kept) -> int:
    """How many configured rules were not kept. A value that is not a list counts as one."""
    if raw_rules is None:
        return 0
    return (len(raw_rules) if isinstance(raw_rules, (list, tuple)) else 1) - len(kept)


def emphasis_label(text: str, sender: str, rules) -> str | None:
    """The label of the first rule a message meets: the rule's sender, when it
    names one, wrote the message, and every term of the rule is in the text."""
    for rule in rules:
        if rule["sender"] and matched_term(sender, (rule["sender"],)) is None:
            continue
        if all(matched_term(text, (term,)) for term in rule["all"]):
            return rule["label"]
    return None


def clean_subject(subject) -> str:
    return strip_re(_TAG_RE.sub("", strip_re(subject), count=1))


def excerpt(message: dict) -> str:
    """The text a message adds: its body, or gog's snippet when there is no body,
    without quoted lines or anything after an "On ... wrote:" line."""
    kept: list[str] = []
    for line in html.unescape(str(message.get("body") or message.get("snippet") or "")).splitlines():
        line = line.strip()
        if _WROTE_LINE_RE.match(line):
            break
        if line and not line.startswith(">"):
            kept.append(line)
    text = " ".join(kept)
    cut = _WROTE_INLINE_RE.search(text)
    return (text[: cut.start()] if cut else text)[:EXCERPT_CHARS].strip()


def sender_name(raw) -> str:
    name, addr = email.utils.parseaddr(str(raw or ""))
    return name or (addr.split("@", 1)[0] if addr else "unknown sender")


def undmarc(raw) -> str:
    """The From line with an IETF DMARC rewrite undone, so the operator's own
    post is recognised as his. The local part encodes the original address
    with ``=40`` in place of ``@``."""
    name, addr = email.utils.parseaddr(str(raw or ""))
    local, _, domain = addr.partition("@")
    if domain.lower() == DMARC_DOMAIN and "=40" in local:
        addr = local.replace("=40", "@", 1)
    return email.utils.formataddr((name, addr)) if name else addr


def _older(entry: dict, floor: datetime) -> bool:
    when = parse_iso(entry["date"])
    return when is not None and when < floor


def _fetch(rows: list[dict], deps: ListDeps, cfg: dict, detail: dict) -> list[dict]:
    """Messages of every thread the search returned. A thread that fails to load
    is read again next tick, and its messages stay unseen until then."""
    messages: list[dict] = []
    tried = failed = 0
    for row in rows:
        tid = str(row.get("thread_id") or "")
        if not tid:
            continue
        tried += 1
        try:
            messages.extend(deps.thread(cfg["account"], tid).get("messages", []))
        except deps.errors as exc:
            failed += 1
            detail[f"thread {tid}"] = type(exc).__name__
    detail.update(read=tried - failed, failed=failed)
    return messages


def _listed(messages: list[dict]) -> dict[str, str]:
    """Each thread that holds a tagged list post, with that list's name."""
    out: dict[str, str] = {}
    for message in messages:
        tag = _TAG_RE.match(strip_re(message.get("subject")))
        if tag:
            out.setdefault(str(message.get("thread_id") or ""), tag.group(1).lower())
    return out


def _entry(message: dict, kind: str, reason: str | None, list_: str, label: str | None) -> dict:
    when = parse_mail_date(message.get("date"))
    return {"message_id": str(message.get("message_id") or ""),
            "thread_id": str(message.get("thread_id") or ""),
            "list": list_,
            "subject": clean_subject(message.get("subject")),
            "sender": "you" if kind == "self" else sender_name(message.get("from")),
            "date": iso(when) if when else "",
            "excerpt": excerpt(message),
            "relevant": reason is not None,
            "reason": reason,
            "emphasis": label,
            "place": place(message)}


def _alert(entry: dict) -> dict:
    when = parse_iso(entry["date"])
    return change("list_mail", NAME, list=entry["list"], subject=entry["subject"], sender=entry["sender"],
                  when=when.strftime("%d %b %H:%MZ") if when else "time unknown", reason=entry["reason"],
                  emphasis=entry["emphasis"], place=entry["place"],
                  message_id=entry["message_id"], thread_id=entry["thread_id"])


def _text(message: dict) -> str:
    """What the terms and the emphasis rules are matched against."""
    return f"{message.get('subject') or ''}\n{excerpt(message)}"


def _reason(message: dict, kind: str, own: set[str], terms, label: str | None) -> str | None:
    """Why a message alerts, or None. Only another person's message can alert.
    An emphasised message alerts under its label when it names no term."""
    if kind != "reply":
        return None
    term = matched_term(_text(message), terms)
    if term is None and str(message.get("thread_id") or "") in own:
        return "your thread"
    return term or label


def _read_threads(messages: list[dict]) -> set[str]:
    """Every thread this tick read, whatever it holds: a thread of drafts only, or
    one with no tagged list post, was read too."""
    return {str(m.get("thread_id") or "") for m in messages}


def _own_threads(sl: dict, read: set[str], messages: list[dict], kinds: list[str]) -> list[str]:
    """Threads the operator posted in, oldest first, capped like the seen ids. A
    thread read this tick is his only when it holds a post of his, so a mark that
    an unsent draft once left is dropped. A thread outside this read keeps its mark."""
    posted = dict.fromkeys(str(m.get("thread_id") or "") for m, kind in zip(messages, kinds) if kind == "self")
    kept = [tid for tid in sl.get("own_thread_ids", []) if tid not in read or tid in posted]
    return cap([tid for tid in dict.fromkeys([*kept, *posted]) if tid])


def _still_there(digest: list[dict], read: set[str], entries: list[dict]) -> list[dict]:
    """The stored entries, without those of a thread read this tick that the thread
    no longer holds as a post: a draft that was sent, saved again or deleted. The
    next read that holds the message again puts its entry back."""
    held = {entry["message_id"] for entry in entries}
    return [e for e in digest if e.get("thread_id") not in read or e.get("message_id") in held]


def _process(messages: list[dict], sl: dict, cfg: dict, selves: set[str], seeding: bool,
             floor: datetime) -> tuple[list, list]:
    """Digest entries for every message in a thread that holds a list post, and an
    alert for each new relevant reply. An unsent draft is no message."""
    read = _read_threads(messages)
    messages = [m for m in messages if not is_draft(m)]
    lists = _listed(messages)
    messages = [m for m in messages if str(m.get("thread_id") or "") in lists]
    kinds = [classify({**m, "from": undmarc(m.get("from"))}, selves) for m in messages]
    own_list = _own_threads(sl, read, messages, kinds)
    own = set(own_list)
    seen = list(sl.get("seen_message_ids", []))
    changes, entries = [], []
    for message, kind in zip(messages, kinds):
        label = emphasis_label(_text(message), sender_name(message.get("from")), cfg["emphasis_rules"])
        reason = _reason(message, kind, own, cfg["all_terms"], label)
        entry = _entry(message, kind, reason, lists[str(message.get("thread_id") or "")], label)
        if not entry["message_id"]:
            continue
        entries.append(entry)
        if entry["message_id"] in seen:
            continue
        seen.append(entry["message_id"])
        if reason and not seeding and not _older(entry, floor):
            changes.append(_alert(entry))
    changes.sort(key=lambda alert: not alert.get("emphasis"))  # emphasised lines go out first; the sort is stable
    sl["seen_message_ids"] = cap(seen)
    sl["own_thread_ids"] = own_list
    return changes, entries


def merge_digest(old: list[dict], new: list[dict], now: datetime, days: int) -> list[dict]:
    """The window's messages, newest first: this tick's entries replace older
    copies of the same message, and anything older than the window, or without a
    readable date, drops out."""
    return merge_recent(old, new, key="message_id", now=now, days=days, cap=DIGEST_CAP)


def collect(slice_: dict, deps: ListDeps, *, now: datetime, config: dict) -> Result:
    cfg = settings(config)
    sl = dict(slice_)
    seeding = "seen_message_ids" not in sl
    try:
        rows = deps.search(cfg["account"], query(cfg), int(cfg["max_results"]))
    except deps.errors as exc:
        return Result(sl, [], skipped=f"gog: {type(exc).__name__}: {str(exc)[:80]}")
    detail: dict = {"threads": len(rows), "at_limit": len(rows) >= int(cfg["max_results"])}
    sl.pop("thread_dates", None)  # kept by the first version of this source; nothing reads it now
    messages = _fetch(rows, deps, cfg, detail)
    if detail["failed"] and not detail["read"]:  # nothing was read, so this tick saw nothing new
        return Result(dict(slice_), [], skipped=f"gog: {detail['failed']} thread reads failed", detail=detail)
    selves = {a.lower() for a in deps.self_addresses()} | {a.lower() for a in cfg.get("self_addresses", [])}
    floor = now - timedelta(days=int(cfg["window_days"]))
    changes, entries = _process(messages, sl, cfg, selves, seeding, floor)
    stored = _still_there(sl.get("digest", []), _read_threads(messages), entries)
    sl["digest"] = merge_digest(stored, entries, now, int(cfg["window_days"]))
    detail.update(messages=len(messages), labelled=sum(1 for m in messages if labels_of(m)),
                  alerts=len(changes), seeding=seeding,
                  emphasis_rules=len(cfg["emphasis_rules"]), emphasis_rules_dropped=cfg["emphasis_dropped"])
    return Result(sl, changes, None, detail)


def describe(result: Result) -> str:
    if result.skipped:
        return f"skipped: {result.skipped}"
    digest = result.slice.get("digest", [])
    relevant = sum(1 for e in digest if e.get("relevant"))
    emphasised = sum(1 for e in digest if e.get("emphasis"))
    tail = f", {emphasised} emphasised" if emphasised else ""
    dropped = result.detail.get("emphasis_rules_dropped", 0)
    tail += f"; {dropped} emphasis rules dropped as malformed" if dropped else ""
    tail += "; the search came back full, so the oldest threads were not read" if result.detail.get("at_limit") else ""
    unlabelled = result.detail.get("messages") and not result.detail.get("labelled")
    tail += "; no message carried Gmail's labels, so Spam, Trash and drafts were not told apart" if unlabelled else ""
    return f"{len(digest)} list messages in the window, {relevant} relevant{tail}"


# ---------------------------------------------------------------------------
# Real and fixture I/O
# ---------------------------------------------------------------------------
def default_deps(config: dict) -> ListDeps:
    import grasp_google as gg  # the real gog route; lazy so a test never needs the binary
    account = settings(config)["account"]

    def selves() -> set[str]:
        try:
            return {gg.resolve_account(account).lower()}
        except ValueError:
            return set()

    return ListDeps(search=gg.gmail_search, thread=gg.gmail_thread, self_addresses=selves,
                    errors=(gg.GogError, OSError, ValueError))


def fixture_deps(directory: Path, selves: frozenset[str] = frozenset({FIXTURE_SELF})) -> ListDeps:
    """Receipts from ``lists_search.json`` and ``lists_thread_<id>.json`` in ``directory``."""
    directory = Path(directory)

    def search(account: str, query_text: str, max_results: int) -> list[dict]:
        path = directory / "lists_search.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def thread(account: str, thread_id: str) -> dict:
        path = directory / f"lists_thread_{thread_id}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"messages": []}

    return ListDeps(search=search, thread=thread, self_addresses=lambda: set(selves))
