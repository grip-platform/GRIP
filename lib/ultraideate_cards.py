"""ultraideate_cards -- the round card: what an /ultraideate round is about, in words the tick can send.

On 2026-12-04 the tick reminded V>> that "1 idea list waits for your pick" and named only a run id
and an age, so nobody could act on it. He decided that every idea message must say what the ideas
are. The tick may call no model, so the words are written once, when ``rank`` records a shortlist,
and the tick only reads them back.

- ``rank`` writes one card per recorded shortlist, right after the shortlist row:
  ``state/ultraideate/rounds/<run_id>.json``, the folder 0700 and the file 0600, through a temporary
  file and an atomic rename. Cards are never deleted: for a round older than the pools below, its card
  may be the only stored copy of its ideas (V>>'s decision of 2026-12-04: no idea list's work is lost).
- ``rank`` also writes every idea to ``state/ultraideate/pools/<run_id>.json`` (``write_pool``), never
  deleted, carrying the full topic -- the pool, unlike the card, is not cut to ``TOPIC_MAX_CHARS`` or
  shielded, since nothing in it is ever sent. V>>, 2026-12-04, after a crash lost a round mid-CONVERGE:
  no idea or topic may be lost, whatever happens next. So ``rank`` writes this file TWICE for one round
  -- the instant DIVERGE's ideas exist, marked ``"ranked": false``, before CONVERGE has scored any of
  them, so a crash, SIGKILL or timeout during CONVERGE's several minutes still leaves every idea and the
  topic on disk; then again at the end, marked ``"ranked": true``, with CONVERGE's scores. The second
  write replaces the first at the same path (``write_pool``'s own temp-file-then-rename is the replace:
  writing twice is enough). Saved even when CONVERGE scored nothing, unlike the shortlist row below. A
  failed write is reported through ``reason``, never left silent.
- A card holds the run id, when it was written, who started the round (``origin``), how the round
  was shown, its coverage counts, the topic (cut to ``TOPIC_MAX_CHARS``), the about line (the
  topic's first sentence, at most ``CARD_WORDS`` words) and Jev's top ``CARD_TOP`` ideas: the id, an
  excerpt of at most ``CARD_WORDS`` words, the combined score and how many criteria were scored. A
  shuffled round keeps those ideas in the order the operator saw them, so the tick never shows
  Jev's rank of a round that was shuffled to measure it.
- Every text is deterministic. It is cleaned (``clean``: control characters, URLs, HTML,
  backticks, ``$(`` and markdown emphasis removed), cut to ``CARD_TEXT_MAX_CHARS``, then passed
  through the public redaction shield. A text the shield could not check is withheld, never stored
  unchecked, and so is every text of a call whose shield answered with the wrong count. The origin
  and the idea ids are tokens code writes, never prose: they are checked against a fixed pattern
  instead, and anything else reads as unrecorded. No model writes or rewrites a card.
- The tick reads a card with ``detail``, which cleans and shields the texts again before they are
  sent.
- ``backfill`` builds cards for rounds still open from the ranking seal each one wrote, when it
  wrote one. A seal does not hold the topic, so such a card says the topic was not recorded.

The shortlist row keeps only a digest of the topic, as before. The card, which only its owner can
read, holds the words.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from claude_dir import get_claude_dir  # noqa: E402

CARD_VERSION = 1
#: The topic is kept up to this many characters.
TOPIC_MAX_CHARS = 500
#: Every text a message shows (the about line, each excerpt) is cut to this length.
CARD_TEXT_MAX_CHARS = 160
#: The about line and each excerpt keep at most this many words.
CARD_WORDS = 25
#: How many of Jev's top ideas a card carries.
CARD_TOP = 3
#: What a card holds in place of a text the redaction shield could not check.
WITHHELD = "(withheld: the redaction shield could not load)"
#: A ranking seal belongs to a shortlist row when it was sealed this close to it, in seconds. A seal's
#: time is cut to the second, so it can read up to a second before the row.
SEAL_MATCH_S = 5
#: A run id as ``record_shortlist`` makes it. Anything else never becomes a file name.
RUN_ID = re.compile(r"[0-9a-f]{12}")

Shield = Callable[[Sequence[str]], List[str]]

_URL = re.compile(r"(?i)\b(?:https?|ftp|file)://\S+|\bwww\.\S+")
_HTML = re.compile(r"<[^<>]{0,200}>")
_EMPHASIS = re.compile(r"[*~`]|(?<!\w)_+|_+(?!\w)")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s|\n")


# ----------------------------------------------------------------------------- deterministic text

def _plain(text) -> str:
    """One line of plain text: control and format characters become spaces, then URLs, HTML tags,
    angle brackets, ``$(``, backticks and markdown emphasis are removed and whitespace is collapsed."""
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in str(text or ""))
    text = _HTML.sub("", _URL.sub("", text)).replace("<", "").replace(">", "")
    return " ".join(_EMPHASIS.sub("", text.replace("$(", "")).split())


def _cap(text: str, max_chars: int) -> str:
    """``text`` cut at a word boundary to at most ``max_chars`` characters, marked with "..." when cut."""
    if len(text) <= max_chars:
        return text
    return text[:max_chars - 3].rsplit(" ", 1)[0].rstrip() + "..."


def _first_words(text: str, n: int = CARD_WORDS) -> str:
    words = text.split()
    return " ".join(words[:n]) + ("..." if len(words) > n else "")


def clean(text, max_chars: int = CARD_TEXT_MAX_CHARS) -> str:
    """A text as a message may carry it: plain (``_plain``) and cut to ``max_chars``."""
    return _cap(_plain(text), max_chars)


def excerpt(text) -> str:
    """An idea's excerpt: its first ``CARD_WORDS`` words, cleaned and cut."""
    return clean(_first_words(_plain(text)))


def about(topic) -> str:
    """The topic's first sentence in at most ``CARD_WORDS`` words, cleaned and cut. A sentence ends at
    a newline or at ".", "!" or "?" followed by a space."""
    first = _SENTENCE_END.split(str(topic or "").strip(), maxsplit=1)[0]
    return excerpt(first)


def _withhold(texts: Sequence[str]) -> List[str]:
    return [WITHHELD if t else t for t in texts]


def _shielded(texts: List[str], shield: Optional[Shield]) -> List[str]:
    """``texts`` through ``shield`` (default ``shield_texts``), one answer per text. A shield that answers
    with a different count has broken its contract, so every text is withheld: zipping the wrong answer
    back onto the texts could leave a later one unshielded (AGORA on GRIP#10379)."""
    out = list((shield or shield_texts)(texts))
    return out if len(out) == len(texts) else _withhold(texts)


#: The shapes of the two tokens a card carries that code, never a person, writes. An origin is a word with
#: an optional ``:name`` ("session", "unrecorded", "stack-dogfood:grasp"); an idea id is a prefix and a
#: number ("idea-224", "seed-2", "rank-1"). Both start with a letter and neither holds a dot, so a bare
#: number or a host name never passes as either, not even after the colon (AGORA on GRIP#10389).
_ORIGIN = re.compile(r"[a-z][a-z-]{0,29}(:[a-z0-9][a-z0-9_-]{0,29})?")
_IDEA_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,19}-[0-9]{1,6}")


def _token(value, pattern: "re.Pattern[str]", default: str) -> str:
    """``value`` when, cleaned, it has the token's shape; ``default`` otherwise, so free text placed in
    a token field never reaches a message (AGORA on GRIP#10377 and GRIP#10379)."""
    text = clean(value, 60)
    return text if pattern.fullmatch(text) else default


def load_shield() -> Shield:
    """The public redaction shield (``lib/redaction_shield.py``) as a function over a list of texts,
    loaded once. When it cannot load, or fails on a text, every non-empty text is withheld: a text the
    shield did not check never reaches a card or a message."""
    try:
        from redaction_shield import Shield as _Shield, load_denylist
        loaded = _Shield(load_denylist(), profile="public")
    except Exception:  # noqa: BLE001 -- fail closed: withhold rather than pass an unchecked text
        return _withhold

    def shield(texts: Sequence[str]) -> List[str]:
        try:
            return [loaded.redact(t).text if t else t for t in texts]
        except Exception:  # noqa: BLE001 -- the same fail-closed rule, per call
            return _withhold(texts)
    return shield


def shield_texts(texts: Sequence[str]) -> List[str]:
    """Each text through a freshly loaded shield (``load_shield``)."""
    return load_shield()(texts)


# ----------------------------------------------------------------------------- building a card

def build(run_id: str, topic: Optional[str], top: Sequence[dict], *, coverage: Dict[str, int],
          shown_order: str = "ranked", shown_ids: Sequence[str] = (), origin: str = "unrecorded",
          source: str = "rank", now: Optional[float] = None, shield: Optional[Shield] = None) -> dict:
    """The card for round ``run_id``.

    ``top`` is Jev's top ideas, best first, each ``{"id", "text", "combined", "scored"}``; only the
    first ``CARD_TOP`` are kept. For a shuffled round they are put in the order of ``shown_ids``, the
    order the operator saw, and an idea not in it goes last in id order. ``topic`` None means it was
    not recorded (a card built from a seal). ``origin`` says who started the round; nothing in this
    module guesses it. Every text is cleaned, cut and shielded (``shield``, default
    ``shield_texts``)."""
    kept = list(top[:CARD_TOP])
    if shown_order == "shuffled":
        position = {str(i): n for n, i in enumerate(shown_ids)}
        kept.sort(key=lambda e: (position.get(str(e.get("id")), len(position)), _id_order(e.get("id"))))
    entries = [{"id": str(e.get("id") or ""), "excerpt": excerpt(e.get("text")),
                "combined": round(float(e.get("combined") or 0.0), 4), "scored": int(e.get("scored") or 0)}
               for e in kept]
    recorded = topic is not None
    texts = _shielded([clean(topic, TOPIC_MAX_CHARS) if recorded else "",
                       about(topic) if recorded else ""] + [e["excerpt"] for e in entries], shield)
    for entry, text in zip(entries, texts[2:]):
        entry["excerpt"] = text
    return {"v": CARD_VERSION, "run_id": run_id, "ts": time.time() if now is None else float(now),
            "origin": origin, "source": source, "shown_order": shown_order, **coverage,
            "topic": texts[0] if recorded else None, "about": texts[1] if recorded else None, "top": entries}


def _id_order(idea_id) -> tuple:
    """``idea-9`` before ``idea-10``: ids sort by their text, then by the number they end with."""
    text = str(idea_id or "")
    prefix, _, number = text.rpartition("-")
    return (prefix, int(number)) if number.isdigit() else (text, -1)


# ----------------------------------------------------------------------------- the card folder

def rounds_dir() -> Path:
    return get_claude_dir() / "state" / "ultraideate" / "rounds"


def card_path(folder: Path, run_id: str) -> Optional[Path]:
    """Where round ``run_id``'s card lives, or None for a run id that is not one ``rank`` makes."""
    return Path(folder) / f"{run_id}.json" if RUN_ID.fullmatch(str(run_id or "")) else None


def write(card: dict, *, folder: Optional[Path] = None) -> Optional[Path]:
    """Write ``card`` to its file: the folder 0700, the file 0600, through a temporary file and an
    atomic rename. Cards are never removed (see the module docstring). Advisory, like
    ``record_shortlist``: the path, or None when nothing could be written. Never raises into the rank
    flow."""
    folder = Path(folder) if folder is not None else rounds_dir()
    path = card_path(folder, card.get("run_id"))
    return None if path is None else _write_json(folder, path, card)


def pools_dir() -> Path:
    return get_claude_dir() / "state" / "ultraideate" / "pools"


def write_pool(run_id: str, ideas: Sequence[dict], *, topic: Optional[str] = None, ranked: bool = True,
               raw_replies: Optional[Sequence[dict]] = None, folder: Optional[Path] = None,
               now: Optional[float] = None, reason: Optional[List[str]] = None) -> Optional[Path]:
    """Every idea round ``run_id`` holds so far to ``<folder>/<run_id>.json`` (the folder 0700, the file
    0600, an atomic rename -- writing this twice for one run id, unranked then ranked, IS the atomic
    replace). A card keeps only the top ideas, for the tick's messages; this keeps them all, with the
    full ``topic`` (never cut, cleaned or shielded -- nothing here is ever sent), so the whole round
    survives once its session's transcript is gone. ``ranked`` says whether ``ideas`` carry CONVERGE's
    scores yet: False for the snapshot taken the instant the ideas exist, before CONVERGE has scored
    any of them; True for the final version. ``raw_replies`` is every speaker's own answer,
    verbatim, before any split, echo filter or dedup touched it -- each call REPLACES the whole
    file, so a caller that keeps writing the same run id must keep passing its own accumulated
    list, or an earlier write's raw replies are gone from the next one (omitted, stored as an
    empty list, not left out of the shape). Never deleted. Advisory, like ``write``: the path, or
    None when nothing was written -- and then, when ``reason`` is given, the reason is appended
    to it rather than left silent."""
    folder = Path(folder) if folder is not None else pools_dir()
    path = card_path(folder, run_id)
    if path is None:
        if reason is not None:
            reason.append(f"invalid run id {run_id!r}")
        return None
    written = time.time() if now is None else now
    payload = {"run_id": run_id, "written": written, "topic": topic, "ranked": ranked,
              "ideas": list(ideas), "raw_replies": list(raw_replies) if raw_replies is not None else []}
    return _write_json(folder, path, payload, reason=reason)


def _write_json(folder: Path, path: Path, data: dict, *, reason: Optional[List[str]] = None) -> Optional[Path]:
    tmp = None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{path.stem}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True, default=str)  # an odd value is kept as text, never lost
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
    except (OSError, TypeError, ValueError) as exc:
        if reason is not None:
            reason.append(f"{type(exc).__name__}: {exc}")
        return None
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)
    return path


def read(folder: Path, run_id: str) -> Optional[dict]:
    """Round ``run_id``'s card, or None when there is none or it cannot be read."""
    path = card_path(folder, run_id)
    if path is None:
        return None
    try:
        card = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return card if isinstance(card, dict) else None


def detail(card: dict, shield: Optional[Shield] = None) -> dict:
    """What a message may say about a round, from its card: who started it, the about line, whether
    the topic was recorded, how it was shown, its top ideas (id and excerpt, in card order) and, once
    GRIP worked on it, the outcome. The texts are cleaned and shielded again here, at send time,
    whatever the file holds."""
    top = [t for t in card.get("top") or [] if isinstance(t, dict)][:CARD_TOP]
    outcome = card.get("outcome") if isinstance(card.get("outcome"), dict) else None
    texts = _shielded([clean(card.get("about")), clean((outcome or {}).get("reason")),
                       clean((outcome or {}).get("note"))] + [clean(t.get("excerpt")) for t in top], shield)
    out = {"origin": _token(card.get("origin"), _ORIGIN, "unrecorded"), "about": texts[0],
           "topic_recorded": bool(card.get("topic")),
           "shown_order": "shuffled" if card.get("shown_order") == "shuffled" else "ranked",
           "top": [{"id": _token(t.get("id"), _IDEA_ID, "?"), "excerpt": text} for t, text in zip(top, texts[3:])]}
    if outcome is not None:
        out["outcome"] = _outcome_fields(outcome, texts[1], texts[2])
    return out


_PR_LINK = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")


def pr_link(value) -> Optional[str]:
    """The first GitHub pull-request link in ``value``, or None. Only that exact shape is kept, because
    ``clean`` removes every other URL."""
    match = _PR_LINK.search(str(value or ""))
    return match.group(0) if match else None


def _outcome_fields(outcome: dict, reason: str, note: str) -> dict:
    """An outcome as a card keeps it: ``reason`` and ``note`` already shielded by the caller, the picked
    ids in their token shape (AGORA on GRIP#10389), and only a GitHub pull-request link."""
    return {"action": clean(outcome.get("action"), 40), "gate": clean(outcome.get("gate"), 40),
            "reason": reason, "pr": pr_link(outcome.get("pr")),
            "picked_ids": [_token(i, _IDEA_ID, "?") for i in outcome.get("picked_ids") or []][:CARD_TOP * 3],
            "note": note, "at": clean(outcome.get("at"), 40)}


def set_outcome(folder: Path, run_id: str, outcome: dict, *, origin: Optional[str] = None,
                shield: Optional[Shield] = None, now: Optional[float] = None) -> Optional[Path]:
    """Record on round ``run_id``'s card what GRIP did with it: the action, the gate that stopped it, the
    plain reason, the pull request, the ids it picked and a note. The reason is cleaned and shielded like
    every other text, and only a GitHub pull-request link is kept as the link. A round with no card gets a
    card holding the outcome alone. ``origin`` fills an unrecorded origin and never replaces a recorded one.
    Advisory, like ``write``: the card's path, or None."""
    card = read(folder, run_id) or {"v": CARD_VERSION, "run_id": run_id, "origin": "unrecorded", "source": "outcome",
                                    "ts": time.time() if now is None else float(now), "shown_order": "ranked",
                                    "topic": None, "about": None, "top": []}
    reason, note = _shielded([clean(outcome.get("reason")), clean(outcome.get("note"))], shield)
    card["outcome"] = _outcome_fields(outcome, reason, note)
    if origin and card.get("origin") in (None, "", "unrecorded"):
        card["origin"] = origin
    return write(card, folder=folder)


# ----------------------------------------------------------------------------- backfill from seals

def _rows(path: Path) -> List[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _seal_time(leaf: dict) -> Optional[float]:
    try:
        return datetime.strptime(str(leaf.get("ts")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def ranking_seals(idr_path: Path) -> List[dict]:
    """Every ``ultraideate-ranking`` leaf in the decision chain, each as ``{"t", "run_id", "ranked"}``."""
    out = []
    for leaf in _rows(idr_path):
        decision = leaf.get("decision")
        if leaf.get("kind") != "ultraideate-ranking" or not isinstance(decision, dict):
            continue
        ranked = [e for e in decision.get("ranked") or [] if isinstance(e, dict)]
        out.append({"t": _seal_time(leaf), "run_id": decision.get("run_id"), "ranked": ranked})
    return out


def _fits(seal: dict, row: dict) -> bool:
    """A seal fits a row when it was sealed within SEAL_MATCH_S of it and its ranked ids are the row's,
    in order; a seal from before entries carried ids fits on the count alone."""
    ids = [str(i) for i in row.get("ranked_ids") or []]
    t, ts = seal["t"], row.get("ts")
    if t is None or not isinstance(ts, (int, float)) or abs(t - ts) > SEAL_MATCH_S:
        return False
    if all("id" in e for e in seal["ranked"]):
        return [str(e["id"]) for e in seal["ranked"]] == ids
    return len(seal["ranked"]) == len(ids)


def seal_for(row: dict, seals: Iterable[dict]) -> Optional[dict]:
    """The one seal that belongs to shortlist ``row``: the seal naming its run id, else the only seal
    that fits it. None when no seal fits, or when more than one does."""
    seals = list(seals)
    named = [s for s in seals if s.get("run_id") and s["run_id"] == row.get("run_id")]
    fitting = named or [s for s in seals if _fits(s, row)]
    return fitting[0] if len(fitting) == 1 else None


def _seal_top(seal: dict, row: dict) -> List[dict]:
    """The seal's best ideas as ``build`` takes them; an entry without an id takes the row's id at the
    same rank, since both list the ranking best first."""
    ids = [str(i) for i in row.get("ranked_ids") or []]
    out = []
    for n, entry in enumerate(seal["ranked"][:CARD_TOP]):
        idea_id = entry.get("id") or (ids[n] if n < len(ids) else f"rank-{n + 1}")
        out.append({"id": idea_id, "text": entry.get("idea"), "combined": entry.get("combined"),
                    "scored": len(entry.get("scores") or {})})
    return out


def _coverage(row: dict) -> Dict[str, int]:
    return {k: int(row.get(k) or 0) for k in ("scored_ideas", "settled_readings", "readings")}


def backfill(*, shortlists: Path, picks: Path, idr_path: Path, folder: Path, dry_run: bool = False,
             now: Optional[float] = None, shield: Optional[Shield] = None) -> dict:
    """Cards for the open rounds that have none, built from their ranking seals.

    A round is open when no picks row carries its run id. A round whose card exists is left alone,
    and a round with no seal that ``seal_for`` accepts gets no card, so the tick says no details were
    recorded for it. The seal does not hold the topic, so a backfilled card says the topic was not
    recorded, and the shuffled order of an old shuffled round was never recorded either: its top ideas
    go in id order, which says nothing of Jev's rank. ``dry_run`` builds the cards and writes nothing.
    Returns the counts and the cards."""
    picked = {str(r.get("run_id")) for r in _rows(picks) if r.get("run_id")}
    seals = ranking_seals(idr_path)
    report: dict = {"open": 0, "existing": [], "no_seal": [], "cards": []}
    for row in _rows(shortlists):
        run_id = str(row.get("run_id") or "")
        if not RUN_ID.fullmatch(run_id) or run_id in picked:
            continue
        report["open"] += 1
        if read(folder, run_id) is not None:
            report["existing"].append(run_id)
            continue
        seal = seal_for(row, seals)
        if seal is None:
            report["no_seal"].append(run_id)
            continue
        card = build(run_id, None, _seal_top(seal, row), coverage=_coverage(row),
                     shown_order=row.get("shown_order") or "ranked", source="backfill", now=now, shield=shield)
        if not dry_run:
            write(card, folder=folder)
        report["cards"].append(card)
    report["written"] = 0 if dry_run else len(report["cards"])
    return report
