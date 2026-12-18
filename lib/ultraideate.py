#!/usr/bin/env python3
"""/ultraideate -- many ideas from outside models, ranked by Jev, picked by the operator.

Three separable steps (the plan's snug-questing-quill.md, Phase 5.5):

  DIVERGE  -- ask GRIP's sovereign council for ideas on a topic, criticism
              suspended. The council has no Anthropic seat by design
              (lib.sovereign_council.DEFAULT_SPEAKERS); this module never adds one.
  CONVERGE -- Jev (TypeSafe's decision model, through HAL ``decide``) scores
              every idea against five operator criteria as ``score`` questions,
              batched under Jev's measured token ceilings.
  COMBINE  -- code, never a model, combines the five scores with operator
              weights into one ranking.

Each step is a plain function taking its outside dependency as a parameter
(``council=`` / ``decide=``), so a test can pass a stub and never reach a
network. Data limit (the operator's words, 2026-10-10): internal and public
text only -- GRIP/HAL code, docs, logs, public legal sources. Never personal
matters, WhatsApp content, children's data, secrets or client documents. Every
send to the council or to Jev goes through the decision-model privacy floor
first (``lib.decision_privacy.may_send``); the council's own redaction shield
runs on top of that, unchanged.

Jev ranks; it does not judge truth. Ideas come from outside models, and their
text could steer Jev (a published benchmark flipped 12.1% of decisions with one
appended opinion) -- so CONVERGE's ranking is advice, and the operator's pick
in ``record_picks`` is the decision this module actually measures.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

_LIB = Path(__file__).resolve().parent
if str(_LIB.parent) not in sys.path:
    sys.path.insert(0, str(_LIB.parent))

# --------------------------------------------------------------------------
# Criteria, the question shape, and Jev's measured limits
# --------------------------------------------------------------------------

#: The five operator-weighted criteria CONVERGE scores every idea against.
CRITERIA: Tuple[str, ...] = ("novelty", "delight", "measurability", "feasibility", "data_safety")

#: One complete sentence per criterion, so each question reads naturally once
#: the idea text is appended under it. Each asks only about what Jev is sent --
#: the topic and the idea -- and common knowledge. "Compared to what GRIP
#: already does" and "GRIP's existing tools" asked about a product no request
#: describes; on run 2e9350ef223b's 49 ideas those two criteria settled 1
#: reading of 49 each, in each of three repeats (2026-11-24).
_CRITERION_TEXT: Dict[str, str] = {
    "novelty": ("Rate how NEW or unexpected this idea is, compared to the usual, obvious "
                "answers to the brainstorm topic."),
    "delight": "Rate how much a user would enjoy or feel delighted by this idea.",
    "measurability": ("Rate how easy it would be to define a clear, falsifiable measure of "
                      "whether this idea actually works."),
    "feasibility": ("Rate how practical this idea is to build or carry out with tools and "
                    "skills that are commonly available."),
    "data_safety": ("Rate how well this idea respects the data limit: internal and public text "
                    "only, never personal, client or children's data."),
}

#: How many levels every criterion is rated on. _read_score reads every answer
#: against this count, so each scale below has exactly this many levels.
LEVEL_COUNT = 5

#: Each criterion's own levels, lowest first. Jev reads a Score's levels as
#: "ordered descriptions" (docs.typesafe.ai/api.md). One generic scale that all
#: five criteria shared ("not at all" ... "very much") left 181 of 245 readings
#: under ASK_BELOW on run 2e9350ef223b's 49 ideas, in each of three repeats;
#: these scales, with the wording above, left 104, 100 and 102 (2026-11-24).
#: The scores moved no more between repeats than before, but more readings now
#: sit near ASK_BELOW and cross it between repeats, which moves the top of the
#: ranking (GRIP#9478).
_CRITERION_LEVELS: Dict[str, Tuple[str, ...]] = {
    "novelty": ("an obvious idea most people would suggest first", "a common idea with a small twist",
                "a less common idea some people would think of", "an unusual idea few people would think of",
                "a surprising idea that is genuinely new"),
    "delight": ("nobody would notice or care", "mildly useful, but nobody would enjoy it", "pleasant to use",
                "fun, and people would tell others about it", "a joy that people would use again and again"),
    "measurability": ("impossible to tell whether it works", "only a vague impression would show whether it works",
                      "a rough count or check would show whether it works",
                      "a clear number would show whether it works",
                      "a simple pass-or-fail test would show whether it works"),
    "feasibility": ("not possible with anything that exists today",
                    "possible only with major new work or special hardware",
                    "possible with a moderate amount of work", "easy with common tools and a little work",
                    "works almost at once with what is already there"),
    "data_safety": ("needs personal, client or children's data", "likely to touch personal data",
                    "might touch personal data unless it is designed with care",
                    "touches almost no personal data", "uses only internal or public data"),
}

#: Below this confidence a Score answer is reported as uncertain, never as the
#: model's verdict (mirrors lib.prompt_routing_score.ASK_BELOW).
ASK_BELOW = 0.5
#: What an unscored criterion counts as when ranking: the middle of the scale.
UNSCORED_VALUE = 0.5

#: Jev's measured ceilings (docs/decide.md, HAL 2026-10-10): a state over 32k
#: tokens, or a request over 64k, is refused outright with no usage recorded.
MAX_REQUEST_TOKENS = 64_000
MAX_STATE_TOKENS = 32_000
#: Rough chars-per-token ratio, the same rule of thumb lib/prefix_compaction.py
#: and others use.
_CHARS_PER_TOKEN = 4
#: A live 664-idea run (docs/measurements/2026-10-12-ultraideate-live-run.md)
#: was refused outright as over_budget: a 1,514-question batch this module
#: estimated at the 64k ceiling measured 40,178-24,068 REAL input tokens for
#: 500-300-question slices of it -- 1.92-1.94x this estimator's own count for
#: the same text. Short, hyphenated, quote-heavy fragments ("Use
#: \"pre-set agenda\"") tokenize less efficiently than 4 chars/token assumes.
#: This factor corrects for it with margin above the measured ratio; it is
#: not a universal tokenizer constant, only a calibration against THIS
#: content shape plus a safety margin for others.
_TOKEN_ESTIMATE_SAFETY_FACTOR = 2.5

#: A split-out idea shorter than this is noise (a stray "Sure," or a blank
#: bullet), not a real idea.
MIN_IDEA_CHARS = 12

#: Either switch turns CONVERGE off: the operator's, and the test suite's
#: fence for every decision-model call (tests/conftest.py).
_OFF = (("GRIP_ULTRAIDEATE", "0"), ("GRIP_CLASSIFY_NO_DECIDE", "1"))

Decide = Callable[[str, dict], Optional[dict]]
Council = Callable[[str], list]


def enabled() -> bool:
    """CONVERGE's switch. DIVERGE has none of its own -- it is gated only by
    the privacy floor and by whatever council callable is injected."""
    return not any(os.environ.get(name, "") == value for name, value in _OFF)


def _floor(text: str, cwd: Optional[str]) -> Tuple[bool, str]:
    try:
        from lib.decision_privacy import may_send
        return may_send(text, cwd=cwd)
    except Exception:  # noqa: BLE001 -- no floor, no send
        return False, "privacy_floor_unavailable"


def _estimate_tokens(text) -> int:
    """A deliberately conservative upper bound, not a real tokenizer -- see
    _CHARS_PER_TOKEN and _TOKEN_ESTIMATE_SAFETY_FACTOR."""
    chars = len(str(text))
    return max(1, int(chars / _CHARS_PER_TOKEN * _TOKEN_ESTIMATE_SAFETY_FACTOR))


# --------------------------------------------------------------------------
# DIVERGE
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Idea:
    """One brainstormed idea: short text, and every speaker who proposed it."""
    id: str
    text: str
    proposed_by: Tuple[str, ...]


@dataclass(frozen=True)
class DivergeResult:
    """DIVERGE's outcome, or why there is none. ``skipped`` names a reason;
    an empty, non-skipped result means the council sat but proposed nothing
    usable. ``raw_replies`` is every speaker's own answer, verbatim, including
    one marked not ok -- the council's real output before any split, echo
    filter or dedup touches it (V>>, 2026-12-05: so a filter can narrow what
    gets RANKED without ever losing what a speaker actually wrote)."""
    ideas: Tuple[Idea, ...] = ()
    speakers_ok: int = 0
    speakers_total: int = 0
    skipped: str = ""
    raw_replies: Tuple[Dict[str, object], ...] = ()


def _diverge_prompt(topic: str) -> str:
    return (
        "Brainstorm as many distinct ideas as you can for the topic below. "
        "Criticism is suspended: this is a divergent brainstorm, not an "
        "evaluation -- do not rank, filter or critique your ideas, a later "
        "step scores and ranks them. List each idea as its own short bullet "
        "point, one or two sentences, as many as you can think of.\n\n"
        f"TOPIC: {topic}"
    )


def _default_council(topic: str) -> list:
    from lib.sovereign_council import fan_out, DEFAULT_SPEAKERS
    results, _wall = fan_out(_diverge_prompt(topic), list(DEFAULT_SPEAKERS))
    return results


def _as_reply(name: str, result: object) -> dict:
    """A speaker's result as the dict every later step reads, its ``text`` always a string. Anything
    that is not a dict (None, a bare string, a list) becomes a reply that is not ok, with its words
    kept, so one odd answer never costs the other speakers theirs."""
    if not isinstance(result, dict):
        return {"name": name, "ok": False, "text": "" if result is None else str(result)}
    text = result.get("text")
    return {"name": name, **result, "text": text if isinstance(text, str) else "" if text is None else str(text)}


def _save_raw_snapshot(run_id: str, topic: str, results: Sequence[dict]) -> None:
    """The round's pool, updated with whatever DIVERGE has heard back so far: every speaker's raw
    reply, and the ideas split from the ones that answered and are not an echo -- written the
    instant each new speaker completes, not only after the slowest one finally returns."""
    ok = [r for r in results if r.get("ok")]
    pairs = [(r.get("name", ""), text) for r in ok for text in _split_ideas(r.get("text", ""))
             if not _is_echo(text, topic)]
    save_pool(run_id, topic, _unranked_pool_entries(dedupe_ideas(pairs)), ranked=False,
             raw_replies=_raw_replies_of(results))


def _live_council(run_id: str, topic: str) -> Council:
    """A DIVERGE council for the real round ``run_id``: dispatches each of the real council's
    speakers SEPARATELY, never sovereign_council.fan_out's one eager
    ``[f.result() for f in futures]`` -- which loses every speaker's answer the moment ANY one
    future raises, because the list comprehension aborts before producing anything. DIVERGE
    waits for its slowest speaker, up to about 10 minutes; before this, that whole wait produced
    nothing recoverable until it finished, because the answers lived only in the executor's
    futures. Here, each speaker's raw reply -- and the ideas split from whoever has answered so
    far -- is saved to the pool (``_save_raw_snapshot``) the moment that speaker completes, so a
    kill anywhere in the wait leaves whatever had already arrived. A speaker whose own call
    raises (``provider_call``'s documented contract is never to, but a lookup bug outside it, or
    a badly behaved third-party client, still could) is caught HERE, per speaker, so it costs
    only that speaker's own share, never another's (V>>, 2026-12-05)."""
    def council(_topic: str) -> list:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from lib.sovereign_council import provider_call, DEFAULT_SPEAKERS
        speakers = list(DEFAULT_SPEAKERS)
        t0 = time.time()
        messages = [{"role": "user", "content": _diverge_prompt(_topic)}]
        results: List[dict] = []
        with ThreadPoolExecutor(max_workers=max(1, len(speakers))) as ex:
            futures = {ex.submit(provider_call, name, messages, t0): name for name in speakers}
            for fut in as_completed(futures):
                name = futures[fut]
                try:
                    result = fut.result()
                except Exception as exc:  # noqa: BLE001 -- one speaker's crash must not cost the others
                    result = {"name": name, "ok": False, "text": f"{type(exc).__name__}: {exc}"}
                results.append(_as_reply(name, result))
                try:
                    _save_raw_snapshot(run_id, topic, results)
                except Exception as exc:  # noqa: BLE001 -- a failed save must not cost the replies still to come
                    print(f"round {run_id}: the replies so far were NOT saved: {type(exc).__name__}: {exc}",
                          file=sys.stderr)
        return results
    return council


#: A bullet/numbered list marker. The plan's own council output shows bold
#: labels riding INSIDE a dash bullet ("- **alpha. Title.** description"),
#: which this already strips correctly, keeping the bold text as part of the
#: idea -- there is deliberately no separate dash-less "**Label.**" rule: an
#: earlier version tried to strip a bold span on its own and, because the
#: idea's own title sits inside that same span, stripped the title along with
#: the markup. A bold header with no leading dash/number instead falls
#: through to the no-markup case below (the whole answer as one idea).
_BULLET = re.compile(r"^\s*(?:[-*•]\s+|\d{1,3}[.)]\s+)")
#: A reasoning block a speaker answers with before its list (DeepSeek's
#: reasoner, GRIP#8824): its bullets are the speaker thinking, never ideas. A
#: block the token limit cut off has no closing tag and runs to the end of the
#: answer; it is dropped to the end, never promoted (Codex on GRIP#8846).
_THINK = re.compile(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|\Z)", re.IGNORECASE | re.DOTALL)
_WORD = re.compile(r"[a-z0-9]{2,}")


def _is_echo(text: str, topic: str) -> bool:
    """An item that adds no word the topic did not already contain is a
    restatement of the prompt, not an idea: the fragments a speaker echoes
    back while it reasons ("unanswered questions", "deterministic gate:
    condition that triggers action" on the 2026-10-29 run, GRIP#8824). Words
    are two characters or longer, so an acronym-only topic ("AI vs ML vs UX")
    is covered too (Codex on GRIP#8846)."""
    words = set(_WORD.findall(text.lower()))
    return bool(words) and words <= set(_WORD.findall(topic.lower()))


def _split_ideas(text: str) -> List[str]:
    """One idea per bullet/numbered item in ``text``; a continuation line joins
    the item above it. A speaker who wrote no list markup at all is read as
    ONE idea -- its whole answer -- never dropped. A reasoning block
    (``<think>…</think>``) is dropped before any of that."""
    text = _THINK.sub("", text)
    ideas: List[str] = []
    current: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if _BULLET.match(line):
            if current:
                ideas.append(" ".join(current).strip())
            current = [_BULLET.sub("", line, count=1).strip()]
        elif not line:
            if current:
                ideas.append(" ".join(current).strip())
            current = []
        elif current:
            current.append(line)
    if current:
        ideas.append(" ".join(current).strip())
    ideas = [i for i in ideas if len(i) >= MIN_IDEA_CHARS]
    return ideas or ([text.strip()] if text.strip() else [])


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def dedupe_ideas(raw: Sequence[Tuple[str, str]]) -> List[Idea]:
    """Flatten ``(speaker, idea_text)`` pairs into one Idea per distinct text,
    in order of first appearance. The same (normalised) text from a SECOND
    speaker credits that speaker on the existing Idea rather than duplicating
    it; a repeat from the SAME speaker is dropped outright."""
    by_key: Dict[str, Idea] = {}
    order: List[str] = []
    for speaker, text in raw:
        text = text.strip()
        key = _normalise(text)
        if not text or not key:
            continue
        if key in by_key:
            existing = by_key[key]
            if speaker not in existing.proposed_by:
                by_key[key] = Idea(existing.id, existing.text, existing.proposed_by + (speaker,))
            continue
        by_key[key] = Idea(f"idea-{len(order) + 1}", text, (speaker,))
        order.append(key)
    return [by_key[k] for k in order]


def _raw_replies_of(results: Sequence[dict]) -> Tuple[Dict[str, object], ...]:
    """Every speaker's own reply, verbatim, as the pool keeps it -- ``ok`` included, so a
    speaker marked not ok still has its text on record, not just an error summary."""
    return tuple({"speaker": str(r.get("name", "")), "ok": bool(r.get("ok")), "text": str(r.get("text", ""))}
                for r in results)


def diverge(topic: str, *, cwd: Optional[str] = None, council: Council = _default_council) -> DivergeResult:
    """DIVERGE: ask the sovereign council for ideas, criticism suspended.

    Never calls the council on text the privacy floor refuses. A council that
    is not at full quorum (the subscription Astra seat is routinely out of
    quota) still returns whatever its live speakers answered -- a dead seat
    among four is not a reason to produce nothing. A council callable that
    raises outright (a bug in an injected or third-party one; the real
    default never does -- see ``_live_council``) is caught here rather than
    left to crash the whole round: whatever it does not return cannot be
    recovered, but the process still finishes and reports why (V>>,
    2026-12-05).
    """
    allowed, why = _floor(topic, cwd)
    if not allowed:
        return DivergeResult(skipped=f"privacy_floor:{why}")
    try:
        results = [_as_reply("", r) for r in council(topic)]
    except Exception as exc:  # noqa: BLE001 -- one bad council call must not crash the whole round
        return DivergeResult(skipped=f"council_error:{type(exc).__name__}: {exc}")
    ok = [r for r in results if r.get("ok")]
    raw = [(r.get("name", ""), text) for r in ok for text in _split_ideas(r.get("text", ""))
           if not _is_echo(text, topic)]
    ideas = dedupe_ideas(raw)
    return DivergeResult(tuple(ideas), len(ok), len(results), skipped="" if ideas else "no_ideas",
                         raw_replies=_raw_replies_of(results))


def merge_seeds(seeds: Sequence[Idea], council: Sequence[Idea]) -> List[Idea]:
    """The operator's seeds first, then DIVERGE's ideas, as one list that CONVERGE scores together.

    A council idea whose normalised text matches a seed is the same idea: its
    speakers are credited on the seed, which keeps its own id, place and
    proposers, and the council copy is not listed twice. A seed repeated in the
    file merges into its first copy the same way, and a blank seed is dropped.
    Seeds are ``seed-N`` and council ideas ``idea-N``, so the two never share an
    id and a pick names exactly one idea.
    """
    merged: List[Idea] = []
    where: Dict[str, int] = {}
    for idea in (*seeds, *council):
        key = _normalise(idea.text)
        if not key:
            continue
        if key not in where:
            where[key] = len(merged)
            merged.append(idea)
            continue
        first = merged[where[key]]
        extra = tuple(p for p in idea.proposed_by if p not in first.proposed_by)
        merged[where[key]] = Idea(first.id, first.text, first.proposed_by + extra)
    return merged


# --------------------------------------------------------------------------
# CONVERGE
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Scored:
    """One idea, with whatever criteria Jev actually settled.

    ``scores`` and ``confidences`` hold only criteria that were answered with
    confidence >= ASK_BELOW; everything else -- never scored, answered but
    uncertain, refused by the floor -- is named in ``skipped`` instead of
    guessed. Mutated in place by CONVERGE as batches come back; frozen only
    stops a caller from rebinding the Idea itself.
    """
    idea: Idea
    scores: Dict[str, float] = field(default_factory=dict)
    confidences: Dict[str, float] = field(default_factory=dict)
    models: Dict[str, str] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)

    def unscored(self) -> Tuple[str, ...]:
        return tuple(c for c in CRITERIA if c not in self.scores)


def _score_question(idea: Idea, criterion: str) -> dict:
    return {"type": "score", "instructions": f"{_CRITERION_TEXT[criterion]}\n\nIDEA: {idea.text}",
           "criteria": list(_CRITERION_LEVELS[criterion])}


def _question_tokens(question: dict) -> int:
    return (_estimate_tokens(question.get("instructions", ""))
           + sum(_estimate_tokens(c) for c in question.get("criteria", [])))


def batch_questions(state: str, questions: Dict[str, dict], *,
                    max_request_tokens: int = MAX_REQUEST_TOKENS,
                    max_state_tokens: int = MAX_STATE_TOKENS) -> List[Dict[str, dict]]:
    """Split ``questions`` into the fewest batches that respect Jev's measured
    ceilings: each batch's ``state`` + its own questions must stay at or under
    ``max_request_tokens``, and ``state`` plus any ONE question must stay at
    or under ``max_state_tokens`` (the stricter per-state ceiling HAL measured,
    kept here per-question as a safety margin rather than only summed once).

    Raises ValueError when ``state`` alone, or a single question alongside it,
    could never be sent regardless of batching -- there is no smaller batch
    that would help.
    """
    state_tokens = _estimate_tokens(state)
    if state_tokens > max_state_tokens:
        raise ValueError(f"state is ~{state_tokens} estimated tokens, over the {max_state_tokens} ceiling")
    batches: List[Dict[str, dict]] = []
    current: Dict[str, dict] = {}
    current_tokens = 0
    for qid, question in questions.items():
        qtok = _question_tokens(question)
        if state_tokens + qtok > max_state_tokens:
            raise ValueError(f"question {qid!r} (~{qtok} tokens) plus state exceeds {max_state_tokens}")
        if current and state_tokens + current_tokens + qtok > max_request_tokens:
            batches.append(current)
            current, current_tokens = {}, 0
        current[qid] = question
        current_tokens += qtok
    if current:
        batches.append(current)
    return batches


def _read_score(answer) -> Optional[Tuple[float, float]]:
    """``(value in 0..1, confidence)`` from a Score answer, or None when it is
    malformed or does not rate along LEVEL_COUNT levels."""
    if not isinstance(answer, dict) or answer.get("type") != "score":
        return None
    probs = answer.get("probabilities")
    if not isinstance(probs, dict) or set(probs) != {str(i) for i in range(LEVEL_COUNT)}:
        return None
    score, confidence = answer.get("score"), answer.get("confidence")
    numbers = list(probs.values()) + [confidence]
    ok_numbers = all(isinstance(n, (int, float)) and not isinstance(n, bool) and 0 <= n <= 1 for n in numbers)
    ok_score = isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= LEVEL_COUNT - 1
    if not ok_numbers or not ok_score:
        return None
    return score / (LEVEL_COUNT - 1), float(confidence)


def _default_decide(state: str, questions: dict) -> Optional[dict]:
    from lib.hal_llm_adapter import _query_grip_decide
    return _query_grip_decide(state, questions, timeout_s=20.0)


def _settle_one(scored: Scored, criterion: str, answer, model: str) -> None:
    read = _read_score(answer)
    if read is None:
        scored.skipped[criterion] = "no_answer"
        return
    value, confidence = read
    if confidence < ASK_BELOW:
        scored.skipped[criterion] = "uncertain"
        return
    scored.scores[criterion] = value
    scored.confidences[criterion] = confidence
    if model:
        scored.models[criterion] = model


def _mark_batch_skipped(batch: Dict[str, dict], results: Dict[str, Scored], reason: str) -> None:
    for qid in batch:
        idea_id, criterion = qid.rsplit(":", 1)
        results[idea_id].skipped.setdefault(criterion, reason)


def _answer_batch(state: str, batch: Dict[str, dict], results: Dict[str, Scored], *,
                  cwd: Optional[str], decide: Decide) -> None:
    text = state + " " + " ".join(q["instructions"] for q in batch.values())
    allowed, why = _floor(text, cwd)
    if not allowed:
        _mark_batch_skipped(batch, results, f"privacy_floor:{why}")
        return
    try:
        result = decide(state, batch)
    except Exception:  # noqa: BLE001 -- advisory; a dead batch leaves its ideas unscored
        result = None
    ok = isinstance(result, dict) and result.get("ok")
    if not ok:
        # The server's own reason (over_budget, spend_refused, rate_limited, ...)
        # is kept rather than collapsed into one generic label -- it is what
        # identified the real cause of the 664-idea live run's first failure.
        # Settled here directly: _settle_one's own generic "no_answer" would
        # otherwise win first via setdefault, since every answers.get(qid)
        # is None when there are no real answers to read.
        reason = result.get("reason") if isinstance(result, dict) else ""
        _mark_batch_skipped(batch, results, f"no_answer:{reason}" if reason else "no_answer")
        return
    answers = result.get("answers") if isinstance(result.get("answers"), dict) else {}
    model = str(result.get("model") or "")
    for qid in batch:
        idea_id, criterion = qid.rsplit(":", 1)
        _settle_one(results[idea_id], criterion, answers.get(qid), model)


def converge(ideas: Sequence[Idea], topic: str, *, cwd: Optional[str] = None,
            decide: Optional[Decide] = None) -> List[Scored]:
    """CONVERGE: Jev's Score for every (idea, criterion) pair, batched under
    the token ceilings. Off (``enabled()`` false), every idea comes back fully
    unscored rather than guessed at. ``decide`` is resolved at call time, so a
    test's stand-in for ``_default_decide`` reaches the CLI path too."""
    decide = decide if decide is not None else _default_decide
    results: Dict[str, Scored] = {idea.id: Scored(idea) for idea in ideas}
    if not enabled():
        for scored in results.values():
            scored.skipped.update({c: "converge_off" for c in CRITERIA})
    if not enabled() or not ideas:
        return list(results.values())
    state = f"Brainstorm topic: {topic}"
    questions = {f"{idea.id}:{c}": _score_question(idea, c) for idea in ideas for c in CRITERIA}
    try:
        batches = batch_questions(state, questions)
    except ValueError as exc:
        _mark_batch_skipped(questions, results, f"over_budget:{exc}")
        return list(results.values())
    for batch in batches:
        _answer_batch(state, batch, results, cwd=cwd, decide=decide)
    return list(results.values())


# --------------------------------------------------------------------------
# COMBINE
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Ranked:
    rank: int
    scored: Scored
    combined: float


def operator_weights(path: Optional[Path] = None) -> Tuple[Dict[str, float], str]:
    """The operator's weight for each of CRITERIA, and how they were obtained.

    ``/hitl-decision-matrix`` (skills/hitl-decision-matrix) persists a locked
    decision as markdown prose, and optionally a hypothesis-engine entry -- as
    of this writing (checked against lib/hitl_decision_matrix.py, 2026-10-12)
    it has no per-criterion NUMERIC store a caller can read back:
    ``Decision.default`` is a free-text string, not a weight, and persistence
    is a vision-doc append, not a queryable value. So this reads the small
    JSON file below, which an operator who has locked these five criteria
    through that skill (or by hand) writes as ``{"novelty": 2.0, ...}``; until
    one exists every criterion is weighted equally, and the caller is told so
    plainly rather than left to assume a real matrix was consulted.
    """
    from lib.claude_dir import get_claude_dir
    source = Path(path) if path is not None else (get_claude_dir() / "state" / "decision-weights" / "ultraideate.json")
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {c: 1.0 for c in CRITERIA}, "equal_weights_no_matrix_found"
    weights = {c: float(raw[c]) for c in CRITERIA
              if isinstance(raw, dict) and isinstance(raw.get(c), (int, float))
              and not isinstance(raw.get(c), bool) and raw[c] > 0}
    if set(weights) != set(CRITERIA):
        return {c: 1.0 for c in CRITERIA}, "equal_weights_incomplete_matrix"
    return weights, "persisted_matrix"


def _combined_value(scored: Scored, weights: Dict[str, float]) -> float:
    have = [c for c in CRITERIA if c in scored.scores]
    denom = sum(weights[c] for c in have)
    return (sum(weights[c] * scored.scores[c] for c in have) / denom) if denom > 0 else 0.0


def _ranking_value(scored: Scored, weights: Dict[str, float]) -> float:
    """The value an idea ranks on: every criterion counts, and an unscored one counts at the scale's midpoint.

    The mean of the scored criteria alone cannot rank: on shortlist a42e424e9e14
    (2026-11-01) an idea scored on data safety alone took 11 of the top 12 places,
    above ideas scored on more criteria. The midpoint rewards and punishes nothing.
    """
    total = sum(weights[c] for c in CRITERIA)
    return sum(weights[c] * scored.scores.get(c, UNSCORED_VALUE) for c in CRITERIA) / total


def combine(scored: Sequence[Scored], weights: Dict[str, float]) -> List[Ranked]:
    """Rank ideas highest first on ``_ranking_value``, and report the weighted mean of what was scored.

    Ties -- including an idea with every criterion unscored, whose combined
    value is 0.0 by construction -- break on DIVERGE's original order: the
    idea found first keeps the earlier rank. An idea with at least one real
    score always outranks one with none, even on a tied combined value, so a
    genuinely low score is never confused with "nothing was measured".
    """
    def sort_key(pair):
        index, s = pair
        return (0 if s.scores else 1, -_ranking_value(s, weights), index)

    ordered = sorted(enumerate(scored), key=sort_key)
    return [Ranked(i + 1, s, _combined_value(s, weights)) for i, (_, s) in enumerate(ordered)]


# --------------------------------------------------------------------------
# Picks log + the measure plan
# --------------------------------------------------------------------------

def _picks_log_path() -> Path:
    from lib.claude_dir import get_claude_dir
    return get_claude_dir() / "logs" / "ultraideate-picks.jsonl"


def _shortlists_log_path() -> Path:
    from lib.claude_dir import get_claude_dir
    return get_claude_dir() / "logs" / "ultraideate-shortlists.jsonl"


def new_run_id() -> str:
    """A fresh run id, the same shape ``record_shortlist`` has always minted. Minting it BEFORE DIVERGE's
    ideas are even scored (V>>, 2026-12-04) is what lets the pool be saved under its final name from the
    first write -- a shortlist row, a card and the pool all end up named by the same id, whether or not
    anything is ever scored."""
    import uuid
    return uuid.uuid4().hex[:12]


def record_shortlist(topic: str, ranked: Sequence[Ranked], *, log_path: Optional[Path] = None,
                     shuffled: bool = False, origin: str = "", wave: str = "",
                     run_id: Optional[str] = None) -> str:
    """Append one shortlist as it is shown to the operator and return its run id.

    One line per `rank` run: ``ts``, ``run_id``, a digest of the topic (never the
    topic's words, which are the operator's), the ranked ids, how many of the
    run's criterion readings Jev settled out of how many it was asked -- the only
    record of a whole run's coverage, since ``rank --json`` shows the top ideas
    alone -- and ``shown_order``: "shuffled" when ``rank --shuffle`` displayed the
    top ideas in random order instead of Jev's own rank, else "ranked". Without
    this tag a shuffled round and a ranked round are indistinguishable in the log,
    and the measure cannot separate Jev's ranking from the operator favouring
    whatever is shown first (GRIP#9471). A later picks row
    carrying the same ``run_id`` closes it; a shortlist with no such row is a round
    the operator never came back to, which the always-on tick (``lib/grip_tick.py``)
    reports after a day (GRIP#8793). Advisory: never raises into the rank flow. The run id is
    returned ONLY when the line was actually written -- a full or read-only disk must never make
    the operator believe a round was recorded when it was not, a later `picks <that run_id> ...`
    would fail with "no shortlist has run id ...", and nothing could ever be picked from it (V>>,
    2026-12-05). The failure is also printed loudly to stderr, naming the path and the reason. A
    ranked set in which nothing was scored is not a shortlist either: nothing is written and the
    run id is empty, so the tick never escalates a round that ranked by divergence order alone
    (GRIP#8824) -- the two empty-string cases are told apart by ``_run_rank``'s own note, not by
    this return value, which is the same "" either way.

    ``origin`` says who started the round ("session", or "stack-dogfood:<product>" for the
    nightly agent) and ``wave`` names the headless run that started it, so that run's runner
    can find the rounds it must record (``record_grip_work``). Each is written only when set.

    ``run_id`` lets a caller that minted its id BEFORE this call (``new_run_id``, so the id
    already names a saved pool by the time CONVERGE even starts) pass it through, so the
    shortlist row and the pool agree on one id; omitted, a fresh one is minted here, as before."""
    coverage = _coverage(ranked)
    if not coverage["scored_ideas"]:
        return ""
    run_id = run_id if run_id is not None else new_run_id()
    path = Path(log_path) if log_path is not None else _shortlists_log_path()
    row = {"ts": time.time(), "run_id": run_id, "topic_digest": _topic_digest(topic),
           "ranked_ids": [r.scored.idea.id for r in ranked], **coverage,
           "shown_order": "shuffled" if shuffled else "ranked"}
    row.update({k: v for k, v in (("origin", origin), ("wave", wave)) if v})
    reason: List[str] = []
    if _append_jsonl(path, row, reason=reason):
        return run_id
    print(f"shortlist row NOT saved to {path}: {reason[0] if reason else 'unknown error'} "
         f"-- round {run_id} was scored and ranked, but cannot be picked by id", file=sys.stderr)
    return ""


#: Who started a round, as ``rank`` records it: lower-case letters, digits and ":._-" only.
ORIGIN = re.compile(r"[a-z0-9][a-z0-9:._-]{0,59}")
#: A headless run's wave id, as the stack-dogfood runner makes it (``<product>-<stamp>``).
WAVE = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")


def round_origin(flag: Optional[str] = None) -> Tuple[str, str]:
    """Who started this ``rank`` run and the wave it belongs to: ``--origin``, else
    ``GRIP_ULTRAIDEATE_ORIGIN``, else "session" -- every headless caller sets the variable
    (the stack-dogfood runner's ``agent_env``), so a run without it is the operator's own.
    A value of the wrong shape is "unrecorded", never guessed; the wave is "" without one."""
    origin = flag or os.environ.get("GRIP_ULTRAIDEATE_ORIGIN") or "session"
    wave = os.environ.get("GRIP_ULTRAIDEATE_WAVE") or ""
    return (origin if ORIGIN.fullmatch(origin) else "unrecorded"), (wave if WAVE.fullmatch(wave) else "")


def _coverage(ranked: Sequence[Ranked]) -> Dict[str, int]:
    """A run's coverage, as its shortlist row and its round card both record it: how many ideas Jev scored
    on at least one criterion, how many criterion readings it settled, and how many it was asked."""
    return {"scored_ideas": sum(1 for r in ranked if r.scored.scores),
            "settled_readings": sum(len(r.scored.scores) for r in ranked),
            "readings": len(ranked) * len(CRITERIA)}


def write_round_card(run_id: str, topic: str, ranked: Sequence[Ranked], shown: Sequence[Ranked], *,
                     shuffled: bool = False, origin: str = "unrecorded", wave: str = "",
                     rounds_dir: Optional[Path] = None) -> Optional[Path]:
    """Write round ``run_id``'s card (``lib/ultraideate_cards.py``) for the always-on tick to say what the
    round is about: the topic, its about line and Jev's top ideas as cleaned, shielded excerpts, in the
    order the operator saw them when the round was shuffled. The shortlist row stays a digest. The round's
    pool (every idea, with the full topic) is a separate write -- ``save_pool``, called before AND after
    this one, never only here -- so it survives even a round this function never reaches (``run_id`` empty:
    CONVERGE scored nothing). Advisory, like ``record_shortlist``: the card's path, or None when nothing
    was written (no run id included)."""
    if not run_id:
        return None
    cards = _cards()
    top = [{"id": r.scored.idea.id, "text": r.scored.idea.text, "combined": r.combined,
            "scored": len(r.scored.scores)} for r in ranked[:cards.CARD_TOP]]
    card = cards.build(run_id, topic, top, coverage=_coverage(ranked),
                       shown_order="shuffled" if shuffled else "ranked",
                       shown_ids=[r.scored.idea.id for r in shown], origin=origin)
    if wave:
        card["wave"] = wave
    return cards.write(card, folder=rounds_dir)


#: "One other place on this machine" when the pool's configured folder cannot be written at all
#: (a read-only or full disk under CLAUDE_DIR). In the home folder, never the system's temporary
#: one: macOS and Linux empty that by themselves, and on Linux every user of the machine shares it
#: (AGORA on GRIP#10483). Named plainly, so a found copy is never a mystery file.
_FALLBACK_POOLS_DIRNAME = "grip-idea-lists-fallback"


def _fallback_pools_dir() -> Path:
    return Path.home() / _FALLBACK_POOLS_DIRNAME


def _try_write_pool(run_id: str, topic: str, entries: Sequence[dict], *, ranked: bool,
                    raw_replies: Optional[Sequence[dict]], folder: Path) -> Tuple[Optional[Path], str]:
    """One attempt to write the pool to ``folder``: the path on success, or None and the reason."""
    cards = _cards()
    reason: List[str] = []
    path = cards.write_pool(run_id, list(entries), topic=topic, ranked=ranked, raw_replies=raw_replies,
                            folder=folder, reason=reason)
    if path is not None:
        return path, ""
    return None, reason[0] if reason else "unknown error"


def save_pool(run_id: str, topic: str, entries: Sequence[dict], *, ranked: bool,
             raw_replies: Optional[Sequence[dict]] = None,
             pools_dir: Optional[Path] = None) -> Tuple[Optional[Path], str]:
    """Write round ``run_id``'s pool (``ultraideate_cards.write_pool``): the full topic, every idea it
    holds so far, and every speaker's raw reply. ``ranked=False`` is the snapshot taken the instant
    DIVERGE's ideas exist, before CONVERGE has scored any of them -- the copy that survives a crash,
    a SIGKILL or a timeout during the minutes CONVERGE runs. ``ranked=True`` is the final version,
    written at the SAME path, which replaces the first write (``write_pool``'s own
    temp-file-then-rename never leaves a reader seeing a half file). Saved even when CONVERGE scored
    nothing, unlike the shortlist row (GRIP#8824: the tick must not nag about an unscored round) --
    the pool is a backup, never an invitation to pick it.

    A save that fails still leaves a copy: when the configured folder cannot be written at all (a
    read-only or full disk), one other place on this machine is tried next (``_fallback_pools_dir``,
    named plainly so a found copy is traceable), and if THAT also fails every idea is printed to
    stderr, never only the top ones -- the one thing that must not also silently fail, so it never
    goes through a serialiser that could raise on an odd value. Every failure along the way is
    printed loudly, naming the path it tried and the reason (V>>, 2026-12-04 and 2026-12-05: no idea
    or topic may be lost, whatever happens next). Ranking still finishes and prints either way: the
    printed ideas are then the last copy.

    Returns the path that actually holds the pool (primary or fallback), or None when nothing could
    be saved anywhere, and -- only then -- the combined reason."""
    folder = Path(pools_dir) if pools_dir is not None else _cards().pools_dir()
    path, primary_why = _try_write_pool(run_id, topic, entries, ranked=ranked, raw_replies=raw_replies,
                                        folder=folder)
    if path is not None:
        return path, ""
    print(f"pool NOT saved to {folder / f'{run_id}.json'}: {primary_why}", file=sys.stderr)
    fallback = _fallback_pools_dir()
    path, fallback_why = _try_write_pool(run_id, topic, entries, ranked=ranked, raw_replies=raw_replies,
                                         folder=fallback)
    if path is not None:
        print(f"pool saved instead to the fallback location: {path}", file=sys.stderr)
        return path, ""
    print(f"pool ALSO not saved to the fallback {fallback / f'{run_id}.json'}: {fallback_why}", file=sys.stderr)
    print(f"--- every idea for round {run_id}, because no file could be saved anywhere ---", file=sys.stderr)
    print(json.dumps({"run_id": run_id, "topic": topic, "ranked": ranked, "ideas": list(entries)},
                     indent=2, default=str), file=sys.stderr)
    return None, f"{primary_why}; fallback to {fallback} also failed: {fallback_why}"


def _unranked_pool_entries(ideas: Sequence[Idea]) -> List[dict]:
    """Every idea DIVERGE (or an ideas file) produced, before CONVERGE has scored or ranked any of them --
    the earliest snapshot, saved the instant the ideas exist. One malformed idea never costs the round its
    list, as ``_pool_entries`` already guards for the ranked version (AGORA on GRIP#10412)."""
    entries = []
    for idea in ideas:
        entry = {"id": idea.id, "text": idea.text}
        try:
            entry["proposed_by"] = list(idea.proposed_by or ())
        except TypeError:
            entry["malformed"] = True
        entries.append(entry)
    return entries


def _pool_entries(ranked: Sequence[Ranked]) -> List[dict]:
    """Every ranked idea as a pool entry. An idea whose proposers or scores cannot be read keeps its id, text
    and rank, and is marked ``malformed``, so one bad idea never costs a round its list (AGORA on
    GRIP#10412)."""
    entries = []
    for r in ranked:
        idea = r.scored.idea
        entry = {"id": idea.id, "text": idea.text, "rank": r.rank}
        try:
            entry.update(proposed_by=list(idea.proposed_by or ()), combined=r.combined,
                         scores=dict(r.scored.scores or {}))
        except (TypeError, ValueError):
            entry["malformed"] = True
        entries.append(entry)
    return entries


def _ensure_no_idea_lost(entries: List[dict], ideas: Sequence[Idea]) -> List[dict]:
    """``entries`` (the ranked pool) with any idea from ``ideas`` (the snapshot taken before
    CONVERGE/COMBINE ran) that is missing from them added back, marked ``"unranked": True`` --
    scoring or combining must never be able to make the final file hold fewer ideas than the one
    already on disk before either of them ran (V>>, 2026-12-05). A no-op when nothing is missing,
    which is every call today: this is a structural guarantee, not a known current bug."""
    present = {e.get("id") for e in entries}
    missing = [idea for idea in ideas if idea.id not in present]
    if not missing:
        return entries
    return entries + [{"id": idea.id, "text": idea.text, "proposed_by": list(idea.proposed_by or ()),
                       "unranked": True} for idea in missing]


def _cards():
    """lib/ultraideate_cards.py, imported bare as the tick imports it, so both read one module."""
    if str(_LIB) not in sys.path:
        sys.path.append(str(_LIB))
    import ultraideate_cards
    return ultraideate_cards


def _topic_digest(topic: str) -> str:
    """The short digest a shortlist row keeps in place of the topic's words."""
    import hashlib
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:8]


def _append_jsonl(path: Path, row: dict, *, reason: Optional[List[str]] = None) -> bool:
    """Append one JSON line; False, never an exception, when it could not be written -- and then,
    when ``reason`` is given, the reason is appended to it rather than left silent."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError as exc:
        if reason is not None:
            reason.append(f"{type(exc).__name__}: {exc}")
        return False
    return True


def _jsonl_rows(path: Path) -> List[dict]:
    """Every JSON object line of ``path``; a missing file or an unreadable line contributes nothing."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _picks_row(topic: str, ranked_ids: Sequence[str], picked_ids: Sequence[str], k: int, run_id,
              shown_order: str = "ranked", chooser: str = "operator") -> dict:
    """One picks row. ``chooser`` is "operator" or "grip"; a row written before the field existed has none
    and reads as the operator's (``row_chooser``)."""
    return {"ts": time.time(), "topic": topic, "k": int(k), "run_id": run_id,
            "ranked_ids": list(ranked_ids), "picked_ids": list(picked_ids), "shown_order": shown_order,
            "chooser": chooser}


def row_chooser(row: dict) -> str:
    """Who made a picks row: "grip" for GRIP's own record of a round it worked on, else "operator" -- every
    row written before GRIP recorded its own picks has no ``chooser`` and is the operator's."""
    return "grip" if row.get("chooser") == "grip" else "operator"


def record_picks(topic: str, ranked: Sequence[Ranked], picked_ids: Sequence[str], *,
                 k: int, log_path: Optional[Path] = None, run_id: Optional[str] = None,
                 shown_order: str = "ranked") -> None:
    """Append one picking session: the full ranked order, which ids the
    operator picked, the top-k size that session was judged against, the
    ``run_id`` of the shortlist it answers (from ``record_shortlist`` or the
    rank command's output), which is what marks that shortlist as picked from,
    and ``shown_order`` ("ranked" or "shuffled") so ``report`` can separate
    Jev's ranking from position bias (GRIP#9471). An EMPTY ``run_id`` is a run
    that scored nothing and recorded no shortlist
    (GRIP#8824): there is nothing to pick from, so nothing is written, and the
    precision measure never sees a row ranked by arrival order. Advisory
    bookkeeping -- never raises into the operator's pick flow. A caller in
    another process than the rank run uses ``record_picks_for_run`` instead."""
    if run_id == "":
        return
    path = Path(log_path) if log_path is not None else _picks_log_path()
    _append_jsonl(path, _picks_row(topic, [r.scored.idea.id for r in ranked], picked_ids, k, run_id, shown_order))


def record_picks_for_run(topic: str, run_id: str, picked_ids: Sequence[str], *, k: int,
                         shortlists_path: Optional[Path] = None, log_path: Optional[Path] = None) -> str:
    """Record a pick made from shortlist ``run_id``, against the FULL ranked order its row holds.

    For a caller that shelled out to ``rank`` and so holds no ``Ranked`` list: it
    used to rebuild one by hand, and 3 of the 23 picks rows that name a recorded
    shortlist (logs as of 2026-11-24) carry a shorter ranked order than that
    shortlist -- 10 ids of 281 on run 81baf51511c1, whose random baseline then
    read 5/10 instead of 5/281. Here the order is copied from the shortlist row,
    and so is its ``shown_order`` tag (GRIP#9471) -- the picks row must carry the
    same "ranked"/"shuffled" value the shortlist did, or ``report``'s breakdown
    by that tag would be checking the wrong thing. Nothing is written, and the
    reason is returned, when the run id has no
    shortlist, the topic's digest differs from the one that shortlist was ranked
    for, a picked id is not in it, the run already has a picks row (a second row
    would count one session twice in ``precision_at_k``), ``k`` is below 1, or
    the write fails. Returns "" when the row was written. An empty pick is a
    valid answer and is recorded."""
    if k < 1:
        return "k must be at least 1"
    ranked_ids, shown_order, why = _shortlist_order(run_id, topic, Path(shortlists_path)
                                                    if shortlists_path is not None else _shortlists_log_path())
    if why:
        return why
    known = set(ranked_ids)
    unknown = [p for p in picked_ids if p not in known]
    if unknown:
        return "not in this shortlist: " + ", ".join(unknown)
    picks_path = Path(log_path) if log_path is not None else _picks_log_path()
    return _append_picks_once(picks_path, run_id, _picks_row(topic, ranked_ids, picked_ids, k, run_id, shown_order))


#: How long a picks write waits for another writer to release the log, in seconds.
_PICKS_LOCK_TIMEOUT_S = 5.0


def _append_picks_once(picks_path: Path, run_id: str, row: dict) -> str:
    """Append ``row`` unless the log already holds a row by the same chooser for ``run_id``, with the check and
    the write under one lock on the log, so two sessions recording the same run at once cannot both write (Codex
    and the council on GRIP#9364). One operator row and one GRIP row may stand for a round; an operator row
    written after GRIP's is marked ``saw_grip_pick``, so the precision measure leaves it out. Returns "" when
    written, else the reason nothing was."""
    if str(_LIB) not in sys.path:
        sys.path.append(str(_LIB))  # lib/file_lock.py imports its sibling modules bare
    from file_lock import FileLock, LockTimeoutError
    try:
        picks_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(picks_path, timeout=_PICKS_LOCK_TIMEOUT_S, sidecar=True):
            by = {row_chooser(r) for r in _jsonl_rows(picks_path) if r.get("run_id") == run_id}
            if row_chooser(row) in by:
                return f"run {run_id} {ALREADY_RECORDED}" + (" by GRIP" if row_chooser(row) == "grip" else "")
            if row_chooser(row) == "operator":
                row = dict(row, saw_grip_pick="grip" in by)
            if not _append_jsonl(picks_path, row):
                return f"could not write {picks_path}"
    except (OSError, LockTimeoutError) as exc:
        return f"could not lock {picks_path}: {exc}"
    return ""


def _shortlist_order(run_id: str, topic: str, path: Path) -> Tuple[List[str], str, str]:
    """The ranked ids of shortlist ``run_id`` and its ``shown_order`` tag, with "" for the reason; or no
    ids, "ranked", and the reason a pick cannot be checked against it."""
    rows = [r for r in _jsonl_rows(path) if run_id and r.get("run_id") == run_id]
    if not rows:
        return [], "ranked", f"no shortlist has run id {run_id!r}"
    if rows[-1].get("topic_digest") != _topic_digest(topic):
        return [], "ranked", "the topic differs from the one this shortlist was ranked for"
    return [str(i) for i in rows[-1].get("ranked_ids") or []], rows[-1].get("shown_order") or "ranked", ""


# --------------------------------------------------------------------------
# GRIP's own picks: the rounds a headless run started, recorded by its runner
# --------------------------------------------------------------------------

#: The top-k a GRIP row is written at. GRIP's rows never enter precision@k; this keeps their shape the same
#: as an operator row's (H823 registered k=5).
GRIP_K = 5
NOT_NAMED = "the agent did not name its pick"
BACKFILL_NOTE = "the overnight agent acted on this round; its choice was not recorded"
#: The words ``_append_picks_once`` uses when the round already holds the chooser's row: not a failure.
ALREADY_RECORDED = "already has a picks row"
#: A round that started this long after a live night wave fired is taken as that wave's, in seconds. The agent
#: is stopped after 1800 s, and the rounds measured on 2026-12-04 started 5 to 21 minutes after the fire.
WAVE_WINDOW_S = 3600
#: The night-run outcomes that mean the agent was started; an item stopped before it ranked nothing.
_AGENT_RAN = ("agent", "changed-paths", "leak-sweep", "tests", "docs", "push-branch", "open-pr")


def wave_rounds(wave: str, shortlists_path: Path) -> List[dict]:
    """Every shortlist row the headless run ``wave`` recorded, oldest first."""
    return [r for r in _jsonl_rows(shortlists_path) if wave and r.get("wave") == wave and r.get("run_id")]


def _named_pick(pick: Optional[dict], row: dict) -> List[str]:
    """The ids ``pick`` names for ``row``'s round, or [] when it names another round, no ids, or an id the
    round does not hold."""
    if not isinstance(pick, dict) or pick.get("run_id") != row.get("run_id"):
        return []
    ids, known = pick.get("picked_ids"), {str(i) for i in row.get("ranked_ids") or []}
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i in known for i in ids):
        return []
    return list(dict.fromkeys(ids))


def _grip_row(row: dict, picked: Sequence[str], note: str, **extra) -> dict:
    """The picks row GRIP writes for shortlist ``row``: chooser "grip", the round's full ranked order copied
    from its row, the ids it picked (maybe none) and a note when it named none."""
    base = _picks_row("", [str(i) for i in row.get("ranked_ids") or []], picked, GRIP_K, row["run_id"],
                      row.get("shown_order") or "ranked", chooser="grip")
    return {**base, "note": note, **extra}


def record_grip_work(wave: str, outcome: dict, *, pick: Optional[dict] = None,
                     shortlists_path: Optional[Path] = None, picks_path: Optional[Path] = None,
                     rounds_dir: Optional[Path] = None, idr_path: Optional[Path] = None) -> List[dict]:
    """GRIP's own record of the rounds a headless run started: those whose shortlist row carries ``wave``.

    Recording is the runner's job, never left to the brief. For each round the picks row with chooser
    "grip" goes first, written under the log's lock only when the round holds no GRIP row yet, so a retry
    or a second runner changes nothing (Codex on GRIP#10379). Only the call that wrote the row then puts
    the outcome on the round's card and seals the row as a signed IDR leaf (``_seal_grip_pick``), because
    the card and the picks log are plain files anyone can edit; the card therefore always matches the
    sealed row. If the card cannot be written, the tick says the outcome was not recorded, which is better
    than leaving the round asking the operator to pick. The row's ids are the ones ``pick`` names
    (``{"run_id", "picked_ids"}``, which the agent may write) when they belong to that round; otherwise the
    row picks nothing and its note says the agent did not name its pick. Returns one entry per round: run
    id, picked ids, note, why no row was written ("" when one was), ``error`` (that reason when the write
    failed, "" when the round already held GRIP's row) and ``seal`` (the leaf's outcome, {} when no row
    was written)."""
    shortlists = Path(shortlists_path) if shortlists_path is not None else _shortlists_log_path()
    picks = Path(picks_path) if picks_path is not None else _picks_log_path()
    cards = _cards()
    folder = Path(rounds_dir) if rounds_dir is not None else cards.rounds_dir()
    out = []
    for row in wave_rounds(wave, shortlists):
        picked = _named_pick(pick, row)
        note = "" if picked else NOT_NAMED
        refused = _append_picks_once(picks, row["run_id"], _grip_row(row, picked, note, wave=wave))
        seal: dict = {}
        if not refused:
            cards.set_outcome(folder, row["run_id"], dict(outcome, picked_ids=picked, note=note))
            seal = _seal_grip_pick(row["run_id"], picked, note, outcome, wave, idr_path)
        out.append({"run_id": row["run_id"], "picked_ids": picked, "note": note, "refused": refused,
                    "error": _write_error(refused), "seal": seal})
    return out


def _write_error(refused: str) -> str:
    """The reason a picks write failed, or "" when nothing failed: no refusal, or the round already held
    the chooser's row, which an earlier run recorded (Codex on GRIP#10379)."""
    return "" if not refused or ALREADY_RECORDED in refused else refused


def _seal_grip_pick(run_id: str, picked: Sequence[str], note: str, outcome: dict, wave: str,
                    idr_path: Optional[Path]) -> dict:
    """Seal GRIP's own pick from round ``run_id``, and what came of it, as a signed IDR leaf, with the signer
    seal_ranking and seal_picks use (Codex on GRIP#10379). The leaf carries the outcome's action, gate and
    pull request, never its reason, which could quote what the leak sweep caught; the round's id stands as
    the prompt, so no topic text enters the chain. Never raises, like seal_picks: a failure is reported in
    the returned dict, and the recorded row stands either way."""
    decision = {"action": "ultraideate-grip-pick", "run_id": run_id, "chooser": "grip",
                "picked_ids": list(picked), "note": note, "wave": wave,
                "outcome": {key: outcome.get(key) for key in ("action", "gate", "pr")}}
    return _seal_leaf(f"ultraideate round {run_id}", "ultraideate-grip-pick", decision,
                      {"run_id": run_id, "wave": wave, "picked_count": len(picked)}, idr_path)


def _agent_started(item: dict) -> bool:
    action = item.get("action")
    return action in ("opened-draft-pr", "no-change") or (action == "blocked" and item.get("blocked_on") in _AGENT_RAN)


def agent_fires(dogfood_log: Path) -> List[dict]:
    """Every live night-wave item whose agent was started: its fire time, product, action and gate."""
    from datetime import datetime
    out = []
    for row in _jsonl_rows(dogfood_log):
        try:
            at = datetime.fromisoformat(str(row.get("at"))).timestamp()
        except ValueError:
            continue
        if row.get("phase") == "escalate" and row.get("live"):
            out += [{"at": at, "product": str(i.get("product") or ""), "action": i.get("action"),
                     "gate": i.get("blocked_on")} for i in row.get("items") or [] if isinstance(i, dict) and _agent_started(i)]
    return out


def _fire_for(row: dict, fires: Sequence[dict]) -> Optional[dict]:
    """The night-wave fire round ``row`` started after, within WAVE_WINDOW_S, or None: the latest such fire
    by its own time, never by its place in the log, which need not be in time order (AGORA on GRIP#10379)."""
    ts = row.get("ts")
    if not isinstance(ts, (int, float)):
        return None
    near = [f for f in fires if 0 <= ts - f["at"] <= WAVE_WINDOW_S]
    return max(near, key=lambda f: f["at"]) if near else None


def grip_backfill(*, shortlists_path: Optional[Path] = None, picks_path: Optional[Path] = None,
                  dogfood_log: Optional[Path] = None, rounds_dir: Optional[Path] = None,
                  dry_run: bool = False, now: Optional[float] = None, idr_path: Optional[Path] = None) -> dict:
    """One-off: GRIP rows for the open rounds the night agent started before GRIP recorded its own picks.

    A round counts when no picks row carries its run id, its shortlist row records no origin (rounds from
    before origins were recorded), and it started within WAVE_WINDOW_S after a live night wave whose agent
    was started (``logs/stack-dogfood.jsonl``). A round that records an origin is left alone, whatever its
    time: "session" is the operator's, and a night round is recorded by its runner (Codex on GRIP#10379).
    Its row picks nothing, says the agent acted on the round and its choice was not recorded, takes the
    round's own time as ``ts`` (the agent acted that night) and the backfill's as ``backfilled_at``, and is
    sealed like a live GRIP row. Its card gets that night's action and gate, never the logged reason, which
    could quote what the leak sweep caught. A round with no matching fire stays the operator's: nothing
    shows the agent started it. A write or seal that fails is named in the report. ``dry_run`` writes
    nothing. GRIP rows never enter precision@k."""
    from lib.claude_dir import get_claude_dir
    shortlists = Path(shortlists_path) if shortlists_path is not None else _shortlists_log_path()
    picks = Path(picks_path) if picks_path is not None else _picks_log_path()
    fires = agent_fires(Path(dogfood_log) if dogfood_log is not None else get_claude_dir() / "logs" / "stack-dogfood.jsonl")
    taken = {r.get("run_id") for r in _jsonl_rows(picks)}
    now = time.time() if now is None else now
    report: dict = {"open": 0, "matched": [], "unmatched": [], "kept_by_origin": [], "errors": []}
    for row in _jsonl_rows(shortlists):
        if not row.get("run_id") or row["run_id"] in taken:
            continue
        report["open"] += 1
        if row.get("origin") not in (None, "", "unrecorded"):
            report["kept_by_origin"].append(row["run_id"])
            continue
        fire = _fire_for(row, fires)
        if fire is None:
            report["unmatched"].append(row["run_id"])
            continue
        report["matched"].append({"run_id": row["run_id"], "product": fire["product"]})
        if not dry_run:
            report["errors"] += _backfill_one(row, fire, picks, rounds_dir, now, idr_path)
    return report


def _backfill_one(row: dict, fire: dict, picks: Path, rounds_dir: Optional[Path], now: float,
                  idr_path: Optional[Path]) -> List[str]:
    """Record one backfilled round as GRIP's and seal it; the failures, named, or [] when none. The row goes
    first, as in ``record_grip_work``, so only the call that wrote it touches the card and the chain."""
    grip = _grip_row(row, [], BACKFILL_NOTE, backfilled_at=now, origin=f"stack-dogfood:{fire['product']}")
    refused = _append_picks_once(picks, row["run_id"], dict(grip, ts=row["ts"]))
    if refused:
        return [f"{row['run_id']}: {_write_error(refused)}"] if _write_error(refused) else []
    cards = _cards()
    outcome = {"action": fire["action"], "gate": fire["gate"], "reason": "", "pr": None, "picked_ids": [],
               "note": BACKFILL_NOTE, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fire["at"]))}
    cards.set_outcome(Path(rounds_dir) if rounds_dir is not None else cards.rounds_dir(), row["run_id"], outcome,
                      origin=f"stack-dogfood:{fire['product']}")
    seal = _seal_grip_pick(row["run_id"], [], BACKFILL_NOTE, outcome, "", idr_path)
    return [] if seal.get("ok") else [f"{row['run_id']}: not sealed ({seal.get('reason', '')})"]


def _mean(values: Sequence[float]) -> Optional[float]:
    values = list(values)
    return sum(values) / len(values) if values else None


def _row_precision(row: dict) -> dict:
    """One session's precision at k, its random baseline, and whether the round was shown "ranked" (Jev's
    own order) or "shuffled" (GRIP#9471: a row logged before that tag existed carries no such field and
    reads as "ranked", the only mode that existed then). A run with fewer ideas than k is judged at its
    own length: otherwise picking the only idea of a one-idea run read precision 0.2 against a baseline of 1.0
    (Codex on GRIP#9364), when a run that short cannot rank better than chance at all."""
    ranked_ids = row.get("ranked_ids") or []
    k = min(int(row.get("k") or 0), len(ranked_ids))
    picked_ids = set(row.get("picked_ids") or [])
    precision = (len(set(ranked_ids[:k]) & picked_ids) / k) if k else None
    random_baseline = (len(picked_ids) / len(ranked_ids)) if ranked_ids else None
    return {"topic": row.get("topic", ""), "k": k, "precision": precision, "random_baseline": random_baseline,
           "shown_order": row.get("shown_order") or "ranked"}


def _summarise(rows: Sequence[dict]) -> dict:
    """Rows, mean precision@k, mean random baseline and their margin for one group of ``_row_precision``
    rows. Handles an empty group: every mean is None, never a division by zero."""
    precisions = [r["precision"] for r in rows if r["precision"] is not None]
    baselines = [r["random_baseline"] for r in rows if r["random_baseline"] is not None]
    mean_p, mean_b = _mean(precisions), _mean(baselines)
    return {"rows": len(rows), "mean_precision_at_k": mean_p, "mean_random_baseline": mean_b,
           "margin": (mean_p - mean_b) if (mean_p is not None and mean_b is not None) else None}


def precision_at_k(log_path: Optional[Path] = None) -> dict:
    """Precision@k of Jev's ranking against what the operator actually picked,
    one row per picking session, alongside the RANDOM baseline (picked_count /
    ranked_count) the pre-registered hypothesis is measured against: that
    fraction is the expected precision@k of a uniformly random ordering of the
    same ideas, for any k. Handles an empty or missing log: ``rows`` is 0 and
    every mean is None, never a division by zero.

    ``by_shown_order`` breaks the same two numbers down by whether that round
    was displayed in Jev's own rank or shuffled (``rank --shuffle``): the
    combined figure above cannot tell Jev's ranking apart from the operator
    favouring whatever is shown first, because every round used to be shown in
    Jev's order. If the "shuffled" group's precision stays near its own
    margin, picks are tracking Jev's rank; if it collapses toward its own
    random baseline, picks were tracking screen position instead (GRIP#9471).

    Only the operator's own picks are measured: a row by GRIP (``row_chooser``) is
    not a judgement of Jev's ranking, and an operator row marked ``saw_grip_pick``
    was made after seeing GRIP's choice, so neither counts. ``grip`` reports them
    apart: GRIP's rows, how many named ideas, and the operator rows left out.
    """
    path = Path(log_path) if log_path is not None else _picks_log_path()
    raw = _jsonl_rows(path)
    measured = _measured_operator_rows(raw)
    rows = [_row_precision(r) for r in measured]
    by_shown_order = {mode: _summarise([r for r in rows if r["shown_order"] == mode])
                      for mode in ("ranked", "shuffled")}
    grip = [r for r in raw if row_chooser(r) == "grip"]
    return {**_summarise(rows), "per_row": rows, "by_shown_order": by_shown_order,
            "grip": {"rows": len(grip), "named": sum(1 for r in grip if r.get("picked_ids")),
                     "operator_after_grip": len(raw) - len(grip) - len(measured)}}


def _measured_operator_rows(raw: Sequence[dict]) -> List[dict]:
    """The operator rows precision measures: those made before any GRIP row for the same round. Exposure
    is read from the log's order as well as from ``saw_grip_pick``, because a writer that bypasses
    ``_append_picks_once``, such as ``record_picks``, never sets the mark (Codex on GRIP#10379)."""
    seen_grip, out = set(), []
    for row in raw:
        if row_chooser(row) == "grip":
            seen_grip.add(row.get("run_id"))
        elif not row.get("saw_grip_pick") and not (row.get("run_id") and row.get("run_id") in seen_grip):
            out.append(row)
    return out


# --------------------------------------------------------------------------
# Sealing the ranked set
# --------------------------------------------------------------------------

def _ranked_entry(r: Ranked) -> dict:
    """One ranked idea as the JSON output and the seal carry it. ``id`` is what a pick names:
    without it a caller rebuilt ids by position from the shortlist log (run b58e370627d1)."""
    return {"rank": r.rank, "id": r.scored.idea.id, "idea": r.scored.idea.text,
           "proposed_by": list(r.scored.idea.proposed_by),
           "combined": r.combined, "scores": dict(r.scored.scores), "unscored": list(r.scored.unscored()),
           "skipped": dict(r.scored.skipped)}


def _converge_note(scored: Sequence[Scored]) -> str:
    """Empty when at least one criterion was scored; otherwise why nothing was,
    as the distinct reasons CONVERGE recorded, so a run that scored nothing
    says so instead of ranking by divergence order (GRIP#8824)."""
    if any(s.scores for s in scored):
        return ""
    reasons = sorted({reason for s in scored for reason in s.skipped.values()}) or ["no reason recorded"]
    return "CONVERGE scored nothing (" + "; ".join(reasons) + "): the shortlist is not recorded"


def seal_ranking(topic: str, ranked: Sequence[Ranked], weights: Dict[str, float],
                 weights_source: str, *, idr_path: Optional[Path] = None, run_id: str = "") -> dict:
    """Seal the ranked idea set as a signed IDR leaf -- the one signer every
    GRIP decision uses (lib.precog.idr.build_idr + append_idr: both
    lib/prove_it_provenance.py and lib/sovereign_council.py._seal_idr build on
    exactly this pair rather than each writing its own signer). Never raises:
    a signing failure is reported, not hidden, and the ranking itself is
    unaffected either way -- sealing is provenance, not a gate.

    ``run_id`` names the shortlist the ranking was recorded as, so the seal and
    its round join by id; before it, they could only be matched by time and
    ranked order (``ultraideate_cards.seal_for``). A run that recorded no
    shortlist has no run id, and the decision then carries none.
    """
    decision = {"action": "ultraideate-ranking", "criteria": list(CRITERIA), "weights": weights,
               "weights_source": weights_source, "ranked": [_ranked_entry(r) for r in ranked]}
    if run_id:
        decision["run_id"] = run_id
    return _seal_leaf(topic, "ultraideate-ranking", decision, {"idea_count": len(ranked)}, idr_path)


def seal_picks(topic: str, run_id: str, picked_ids: Sequence[str], k: int, *,
               idr_path: Optional[Path] = None) -> dict:
    """Seal the operator's pick from shortlist ``run_id`` as a signed IDR leaf, with the signer seal_ranking
    uses. The picks log is plain JSONL that anyone can edit, so a later ATTACK or DECIDE step could not prove
    which choice started it (Codex on GRIP#9364). The leaf names the run id, so the shortlist it answers can be
    found. Never raises, like seal_ranking: a failure is reported, and the recorded pick stands either way."""
    decision = {"action": "ultraideate-picks", "run_id": run_id, "picked_ids": list(picked_ids), "k": int(k)}
    return _seal_leaf(topic, "ultraideate-picks", decision, {"run_id": run_id, "picked_count": len(picked_ids)},
                      idr_path)


def _seal_leaf(topic: str, kind: str, decision: dict, inputs: dict, idr_path: Optional[Path]) -> dict:
    """Append one signed IDR leaf for an ultraideate record, and report the outcome rather than raise."""
    from lib.precog.idr import build_idr, append_idr
    try:
        idr = build_idr(prompt=topic, fingerprint="ultraideate", decision=decision,
                        predecessor_idr=None, depth=0, kind=kind, inputs=inputs)
        append_idr(idr, path=idr_path)
    except Exception as exc:  # noqa: BLE001 -- sealing is advisory, never fatal to what it seals
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "idr_id": idr.id, "custody": idr.audit.get("custody", "")}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

#: The ids GRIP itself gives an idea: the council's, and the operator's own seeds.
_FILE_IDEA_ID = re.compile(r"(?:idea|seed)-[1-9][0-9]{0,5}")


def _salvage_items(text: str) -> list:
    """Every whole item before the damage in a JSON list that was cut off (a copy that stopped half
    way, a full disk): the list under ``ideas`` or ``ranked``, else the first list. [] when none."""
    named = re.search(r'"(?:ideas|ranked)"\s*:\s*\[', text)
    at = named.end() if named else text.find("[") + 1
    decoder, items = json.JSONDecoder(), []
    while at:
        at = re.compile(r"[\s,]*").match(text, at).end()
        try:
            item, at = decoder.raw_decode(text, at)
        except ValueError:
            break
        items.append(item)
    return items


def _read_ideas_json(path: Path, *, salvage: bool) -> object:
    """The file's JSON. With ``salvage``, a file that was cut off still gives the whole items before
    the damage, and stderr says how many: the operator must know that the file on disk is not the
    whole list. Without it the run stops: a round must not go to the council with only some seeds."""
    raw = Path(path).read_bytes()
    try:
        return json.loads(raw)
    except ValueError as exc:  # a UnicodeDecodeError, from a cut inside a character, is one too
        items = _salvage_items(raw.decode("utf-8", errors="replace")) if salvage else []
        if not items:
            raise
        print(f"{path} is cut off or damaged ({exc}); using the {len(items)} whole ideas before the damage",
              file=sys.stderr)
        return items


def _ideas_in(data: object, path: Path) -> list:
    """The list of ideas in a loaded file, or a ValueError naming what is missing: a file with no list
    must stop the run, never pass for a round of no ideas (or a seeds file of no seeds)."""
    items = data.get("ideas", data.get("ranked")) if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError(f"{path} holds no list of ideas: expected a JSON list, or one under 'ideas' or 'ranked'")
    return items


def _kept_ids(items: Sequence[object], prefix: str) -> Dict[int, str]:
    """The ids a rescued round's ideas already carry, by position, or {} when they cannot all be used.
    Only for ``--ideas-file``, where nothing else is numbered: the operator can then still pick by the
    ids the first run showed. A seeds file is always numbered afresh, beside the council's ideas."""
    ids = {i: item.get("id") for i, item in enumerate(items) if isinstance(item, dict)}
    if prefix != "idea" or len(ids) < len(items):
        return {}
    if not all(isinstance(v, str) and _FILE_IDEA_ID.fullmatch(v) for v in ids.values()):
        return {}
    return ids if len(set(ids.values())) == len(ids) else {}


def _proposers(value: object, source: Tuple[str, ...]) -> Tuple[str, ...]:
    """Who proposed a file's idea: the names it gives, one name given as plain text, else ``source``."""
    if isinstance(value, str):
        value = [value]
    return tuple(str(v) for v in value) if isinstance(value, (list, tuple)) and any(value) else source


def _load_ideas_file(path: Path, *, prefix: str = "idea") -> List[Idea]:
    """Ideas from a JSON file, numbered ``<prefix>-1`` upward in file order, or with the ids they
    already carry when the file is one of GRIP's own (``_kept_ids``). An ``--ideas-file`` that was cut
    off still gives every whole idea before the cut (``_read_ideas_json``).

    Reads every shape a round might need rescuing from: a bare list of strings; the
    --ideas-file/--seeds-file shape, a dict with ``"ideas"`` (each item a string or
    ``{"text", "proposed_by"}``); and GRIP's own two output shapes, fed straight back in --
    a saved pool file (a dict with ``"ideas"``, each entry already carrying ``"text"``) and
    ``rank --json``'s own printout (a dict with ``"ranked"`` instead of ``"ideas"``, each
    entry's text under ``"idea"`` instead of ``"text"``). An item with no text under either
    key is skipped, never a reason to abort every other idea in the file -- rescuing a round
    has to be one obvious command, not a format the tool itself cannot read back (V>>,
    2026-12-05)."""
    items = _ideas_in(_read_ideas_json(path, salvage=prefix == "idea"), path)
    kept = _kept_ids(items, prefix)
    ideas = []
    source = (f"file:{Path(path).name}",)  # an idea of unstated origin is the file's, never claimed as the operator's
    for i, item in enumerate(items):
        if isinstance(item, str):
            text, proposed_by = item, source
        elif isinstance(item, dict):
            raw_text = item["text"] if "text" in item else item.get("idea")
            if raw_text is None:
                continue
            text, proposed_by = str(raw_text), _proposers(item.get("proposed_by"), source)
        else:
            continue
        ideas.append(Idea(kept.get(i) or f"{prefix}-{i + 1}", text, proposed_by))
    return ideas


def _score_part(scored: Scored, criterion: str) -> str:
    if criterion in scored.scores:
        return f"{criterion}={scored.scores[criterion]:.2f}"
    return f"{criterion}=unscored({scored.skipped.get(criterion, '?')})"


def _print_ranked(ranked: Sequence[Ranked], weights: Dict[str, float], weights_source: str, note: str,
                  seed_ids: frozenset = frozenset()) -> None:
    print(note)
    print(f"weights: {weights} ({weights_source})")
    for r in ranked:
        s = r.scored
        parts = [_score_part(s, c) for c in CRITERIA]
        seed = " (seed)" if s.idea.id in seed_ids else ""
        print(f"#{r.rank} [{r.combined:.2f}] {s.idea.text}")
        print(f"    machine reading, precision unmeasured -- {', '.join(parts)}")
        print(f"    id {s.idea.id}{seed}, proposed by: {', '.join(s.idea.proposed_by)}")


def _print_seal_outcome(outcome: dict) -> None:
    if not outcome.get("ok"):
        print(f"seal: FAILED -- {outcome.get('reason', 'unknown error')}")
        return
    from lib.precog.idr import CUSTODY_DEMO
    if outcome.get("custody") == CUSTODY_DEMO:
        print(f"seal: WARNING -- sealed with a demo shared key (not a real signature), idr {outcome['idr_id']}. "
             "Run under ~/.grip/venv/bin/python for a real seal.")
    else:
        print(f"seal: sealed idr {outcome['idr_id']} (custody: {outcome.get('custody', '?')})")


def _diverge_note(ideas: List[Idea], result: DivergeResult) -> str:
    if result.skipped and not ideas:
        return f"DIVERGE skipped: {result.skipped}"
    return f"DIVERGE: {len(ideas)} ideas from {result.speakers_ok}/{result.speakers_total} speakers"


def _ideas_for(args: argparse.Namespace, cwd: str, *,
               run_id: Optional[str] = None) -> Tuple[List[Idea], str, frozenset, Tuple[dict, ...]]:
    """The ideas a rank run scores, the note that says where they came from, the ids of the seeds
    among them, and every speaker's raw reply (empty when DIVERGE never ran): the file named by
    ``--ideas-file`` (DIVERGE skipped), else DIVERGE's own result with ``--seeds-file``'s seeds
    first. The seeds file is read before DIVERGE runs, so a file that cannot be read stops the run
    before any council call is spent. ``run_id`` (given only once the caller has minted one, as
    ``_run_rank`` now always does before calling this) switches DIVERGE to ``_live_council``, which
    saves each speaker's raw reply and the ideas split from them to the round's pool as they
    arrive; omitted, DIVERGE uses the plain, non-persisting default council, as before."""
    if args.ideas_file:
        ideas = _load_ideas_file(Path(args.ideas_file))
        seed_ids = frozenset(idea.id for idea in ideas if idea.id.startswith("seed-"))  # still the operator's own
        return ideas, f"loaded {len(ideas)} ideas from {args.ideas_file}; DIVERGE skipped", seed_ids, ()
    seeds = _load_ideas_file(Path(args.seeds_file), prefix="seed") if args.seeds_file else []
    council = _live_council(run_id, args.topic) if run_id else _default_council
    result = diverge(args.topic, cwd=cwd, council=council)
    council_ideas = list(result.ideas)
    note = _diverge_note(council_ideas, result)
    if not args.seeds_file:
        return council_ideas, note, frozenset(), result.raw_replies
    ideas = merge_seeds(seeds, council_ideas)
    kept = {idea.id for idea in ideas}
    seed_ids = frozenset(seed.id for seed in seeds if seed.id in kept)
    # Counted directly against the seed texts, so a council idea that merges with another council
    # idea is never reported as a seed's copy (round 2 of the council on GRIP#9364).
    seed_keys = {_normalise(seed.text) for seed in seeds} - {""}
    credited = sum(1 for idea in council_ideas if _normalise(idea.text) in seed_keys)
    return ideas, (f"{note}; seeds: {len(seed_ids)} from {args.seeds_file}, "
                   f"council copies credited to a seed: {credited}"), seed_ids, result.raw_replies


def _shown(ranked: Sequence[Ranked], top: int, seed_ids: frozenset, *, shuffle: bool = False,
          rng: Optional[object] = None) -> List[Ranked]:
    """The first ``top`` ranked ideas, then every seed ranked below them: the operator's own
    idea is always shown, whatever its rank.

    ``shuffle`` randomises the DISPLAY order of that head alone (never the always-shown seed
    tail, and never Jev's own rank, which ``ranked_ids`` keeps as the true order precision is
    measured against) -- so a round can separate Jev's ranking from the operator's tendency to
    pick whatever is shown first (GRIP#9471). ``rng`` defaults to the ``random`` module's own
    default instance; a test injects an object with a ``shuffle`` method instead, for a
    deterministic reorder."""
    import random
    head = list(ranked[:top])
    if shuffle:
        (rng or random).shuffle(head)
    return head + [r for r in ranked[top:] if r.scored.idea.id in seed_ids]


def _diverge_and_save(args: argparse.Namespace, cwd: str,
                      run_id: str) -> Tuple[List[Idea], str, frozenset, Tuple[dict, ...]]:
    """DIVERGE (or load ``--ideas-file``) for round ``run_id``, then save its pool the instant the
    full idea list exists -- before CONVERGE's several minutes of scoring -- carrying forward
    whatever raw replies the live council already persisted per speaker (V>>, 2026-12-04/05)."""
    ideas, note, seed_ids, raw_replies = _ideas_for(args, cwd, run_id=run_id)
    if ideas:
        save_pool(run_id, args.topic, _unranked_pool_entries(ideas), ranked=False, raw_replies=raw_replies)
    return ideas, note, seed_ids, raw_replies


def _no_shortlist_note(run_id: str, scored: Sequence[Scored]) -> str:
    """Why this round has no shortlist row, for the operator: told apart from CONVERGE scoring
    nothing (GRIP#8824, no round to pick from) rather than a write that failed on a round that WAS
    fully scored and ranked (V>>, 2026-12-05) -- ``record_shortlist`` returns "" either way, so
    this is the only place the two are told apart."""
    if any(s.scores for s in scored):
        return (f"round id {run_id}: every idea was scored and ranked, but the shortlist row could "
               f"not be saved (see above) -- nothing can be picked from this round by id; every "
               f"idea is still in the pool above")
    return f"round id {run_id}: CONVERGE scored nothing, so no shortlist was recorded -- every idea is still in the pool above"


def _print_rank_result(args: argparse.Namespace, note: str, shown: Sequence[Ranked], seed_ids: frozenset,
                       weights: Dict[str, float], weights_source: str, shown_order: str,
                       shortlist_id: str, pool_field: str, run_id: str, scored: Sequence[Scored]) -> None:
    if args.json:
        entries = [dict(_ranked_entry(r), seed=r.scored.idea.id in seed_ids) for r in shown]
        print(json.dumps({"note": note, "run_id": shortlist_id, "pool": pool_field, "weights": weights,
                         "weights_source": weights_source, "shown_order": shown_order, "ranked": entries},
                        indent=2))
        return
    _print_ranked(shown, weights, weights_source, note, seed_ids)
    print(f"pool: {pool_field}")
    if shortlist_id:
        tag = " (shown shuffled, to separate Jev's rank from position bias)" if shown_order == "shuffled" else ""
        print(f"run id {shortlist_id}{tag} (when the operator has picked: "
             f"python -m lib.ultraideate picks {shortlist_id} <ids> --topic <the same topic>)")
    else:
        print(_no_shortlist_note(run_id, scored))


def _run_rank(args: argparse.Namespace) -> int:
    cwd = os.getcwd()
    # V>>, 2026-12-05: the id is minted before DIVERGE even runs, not just before CONVERGE, so the
    # live council (_live_council) can save each speaker's raw reply the instant it answers.
    run_id = new_run_id()
    # Said before anything can go wrong: whoever reads a round that was cut off must know which file has it.
    print(f"round id {run_id}: every answer is saved as it arrives, in {_cards().pools_dir() / f'{run_id}.json'}",
          file=sys.stderr)
    ideas, note, seed_ids, raw_replies = _diverge_and_save(args, cwd, run_id)
    if not ideas:
        print(f"{note} (round id {run_id})")
        return 1
    scored = converge(ideas, args.topic, cwd=cwd)
    weights, weights_source = operator_weights()
    ranked = combine(scored, weights)
    note = "; ".join(part for part in (note, _converge_note(scored)) if part)
    shown = _shown(ranked, args.top, seed_ids, shuffle=args.shuffle)
    origin, wave = round_origin(args.origin)
    shortlist_id = record_shortlist(args.topic, ranked, shuffled=args.shuffle, origin=origin, wave=wave,
                                    run_id=run_id)
    write_round_card(shortlist_id, args.topic, ranked, shown, shuffled=args.shuffle, origin=origin, wave=wave)
    # The ranked pool replaces the unranked one at the SAME path, unconditionally -- even when CONVERGE
    # scored nothing and so recorded no shortlist row and no card (GRIP#8824): the pool is a backup, not
    # an invitation to pick, and it is the one artefact this round can never finish without. Never fewer
    # ideas than the snapshot already on disk: anything scoring or combining somehow dropped is added
    # back, marked unranked (V>>, 2026-12-05).
    final_entries = _ensure_no_idea_lost(_pool_entries(ranked), ideas)
    pool_path, pool_reason = save_pool(run_id, args.topic, final_entries, ranked=True, raw_replies=raw_replies)
    pool_field = str(pool_path) if pool_path else f"NOT SAVED ({pool_reason})"
    shown_order = "shuffled" if args.shuffle else "ranked"
    _print_rank_result(args, note, shown, seed_ids, weights, weights_source, shown_order, shortlist_id,
                       pool_field, run_id, scored)
    if args.seal:
        _print_seal_outcome(seal_ranking(args.topic, ranked, weights, weights_source, run_id=shortlist_id))
    return 0


def _run_cards(args: argparse.Namespace) -> int:
    """``cards backfill``: cards for open rounds that have none, from the ranking seals they wrote."""
    from lib.claude_dir import get_claude_dir, install_dir
    cards = _cards()
    # A linked worktree's own idr.jsonl is empty (state/ is gitignored); the
    # seals a card backfills from were sealed onto the worktree's install.
    idr_path = install_dir(get_claude_dir()) / "state" / "precog" / "idr.jsonl"
    report = cards.backfill(shortlists=_shortlists_log_path(), picks=_picks_log_path(),
                            idr_path=idr_path,
                            folder=cards.rounds_dir(), dry_run=args.dry_run)
    if args.json:
        print(json.dumps(report, indent=1))
        return 0
    verb = "would write" if args.dry_run else "wrote"
    print(f"cards backfill: {report['open']} open round(s); {verb} {len(report['cards'])} card(s); "
          f"{len(report['existing'])} already had one; {len(report['no_seal'])} have no seal to build one from")
    print("\n".join(map(_card_summary, report["cards"])))
    return 0


def _card_summary(card: dict) -> str:
    """A backfilled card in a few lines: its run id, how it was shown, and its top ideas as excerpts."""
    lines = [f"  {card['run_id']} ({card['shown_order']}): topic not recorded"]
    lines += [f"    {n}. {entry['id']}: {entry['excerpt']} (excerpt)" for n, entry in enumerate(card["top"], 1)]
    return "\n".join(lines)


def _run_report(args: argparse.Namespace) -> int:
    log_path = Path(args.log_file) if args.log_file else None
    report = precision_at_k(log_path)
    if args.json:
        print(json.dumps(report, indent=2))
    elif report["rows"] == 0:
        print("no picks recorded yet")
    else:
        print(f"{report['rows']} picking session(s); mean precision@k = {report['mean_precision_at_k']:.2f}; "
             f"random baseline = {report['mean_random_baseline']:.2f}; margin = {report['margin']:.2f}")
        for mode in ("ranked", "shuffled"):
            group = report["by_shown_order"][mode]
            if group["rows"]:
                print(f"  shown {mode}: {group['rows']} session(s); precision@k = "
                     f"{group['mean_precision_at_k']:.2f}; baseline = {group['mean_random_baseline']:.2f}; "
                     f"margin = {group['margin']:.2f}")
    grip = report["grip"]
    if not args.json and (grip["rows"] or grip["operator_after_grip"]):
        print(f"not counted: {grip['rows']} pick(s) by GRIP itself, {grip['named']} naming ideas; "
              f"{grip['operator_after_grip']} operator pick(s) made after GRIP's")
    return 0


def _run_grip_backfill(args: argparse.Namespace) -> int:
    """``grip-backfill``: GRIP rows for the open rounds the night agent started before it recorded its own."""
    report = grip_backfill(dry_run=args.dry_run)
    if args.json:
        print(json.dumps(report, indent=1))
        return 0
    verb = "would record" if args.dry_run else "recorded"
    print(f"grip-backfill: {report['open']} open round(s); {verb} {len(report['matched'])} as worked on by the "
          f"night agent; {len(report['unmatched'])} match no night-wave fire and stay the operator's; "
          f"{len(report['kept_by_origin'])} record an origin and are left alone")
    print("\n".join(f"  {m['run_id']} (stack-dogfood:{m['product']})" for m in report["matched"]))
    for error in report["errors"]:
        print(f"  failed: {error}")
    return 1 if report["errors"] else 0


def _origin_arg(value: str) -> str:
    if not ORIGIN.fullmatch(value):
        raise argparse.ArgumentTypeError("lower-case letters, digits and ':._-' only, such as stack-dogfood:grasp")
    return value


def _run_picks(args: argparse.Namespace) -> int:
    picked = list(dict.fromkeys(args.picked))  # one id picked twice is one pick
    why = record_picks_for_run(args.topic, args.run_id, picked, k=args.k)
    if why:
        print(f"picks: nothing recorded -- {why}")
        return 1
    print(f"picks: recorded {len(picked)} picked id(s) for run {args.run_id}, judged at k={args.k}")
    if args.seal:
        _print_seal_outcome(seal_picks(args.topic, args.run_id, picked, args.k))
    return 0


def _add_rank_parser(sub) -> None:
    rank = sub.add_parser("rank", help="DIVERGE + CONVERGE + COMBINE for one topic")
    rank.add_argument("topic")
    source = rank.add_mutually_exclusive_group()
    source.add_argument("--ideas-file", help="rank an existing JSON list of ideas; skips DIVERGE")
    source.add_argument("--seeds-file", help=("the operator's own ideas, in the --ideas-file format: DIVERGE "
                                              "still runs, every idea is scored together, each seed keeps its "
                                              "proposed_by, and every seed is shown whatever its rank"))
    rank.add_argument("--top", type=int, default=10,
                      help="how many ranked ideas to show (default 10), plus any seed ranked below them")
    rank.add_argument("--json", action="store_true")
    rank.add_argument("--seal", action="store_true", help="seal the full ranked set as a signed IDR leaf")
    rank.add_argument("--origin", type=_origin_arg, default=None,
                      help=("who started this round, such as stack-dogfood:grasp (default: "
                            "$GRIP_ULTRAIDEATE_ORIGIN, else session); the shortlist row and the round card carry it"))
    rank.add_argument("--shuffle", action="store_true",
                      help=("show the --top ideas in random order instead of Jev's rank, and tag the "
                            "shortlist (and, via picks, its pick) \"shown_order\": \"shuffled\" -- so "
                            "report can separate Jev's ranking from the operator picking whatever is "
                            "shown first (GRIP#9471); Jev's own rank is unchanged either way"))


def _add_record_parsers(sub) -> None:
    report = sub.add_parser("report", help="precision@k of Jev's ranking against operator picks")
    report.add_argument("--log-file", help="an alternate picks log (default: logs/ultraideate-picks.jsonl)")
    report.add_argument("--json", action="store_true")

    picks = sub.add_parser("picks", help="record the operator's pick against the full ranked order of a rank run")
    picks.add_argument("run_id", help="the run id that rank printed")
    picks.add_argument("picked", nargs="*", help="every idea id the operator picked; none is a valid answer")
    picks.add_argument("--topic", required=True, help="the topic exactly as it was ranked; checked against the run")
    picks.add_argument("--k", type=int, default=5, help="the top-k the pick is judged at (default 5, as H823 registered)")
    picks.add_argument("--seal", action="store_true", help="also seal the recorded pick as a signed IDR leaf")


def _add_backfill_parsers(sub) -> None:
    cards = sub.add_parser("cards", help="the round cards the always-on tick reads to say what a round is about")
    cards.add_argument("action", choices=["backfill"],
                       help="backfill: build cards for open rounds that have none, from their ranking seals")
    cards.add_argument("--dry-run", action="store_true", help="build the cards and print them; write nothing")
    cards.add_argument("--json", action="store_true")

    grip = sub.add_parser("grip-backfill", help=("one-off: record the open rounds the night agent started as "
                                                 "GRIP's, so the tick stops asking the operator to pick from them"))
    grip.add_argument("--dry-run", action="store_true", help="say what would be recorded; write nothing")
    grip.add_argument("--json", action="store_true")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="DIVERGE + CONVERGE + COMBINE: outside ideas, Jev-ranked, operator-picked")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for add in (_add_rank_parser, _add_record_parsers, _add_backfill_parsers):
        add(sub)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    return {"rank": _run_rank, "report": _run_report, "picks": _run_picks, "cards": _run_cards,
            "grip-backfill": _run_grip_backfill}[args.cmd](args)


if __name__ == "__main__":
    # The shebang is /usr/bin/env python3, which need not be an interpreter
    # that can dual-sign (--seal). Without this the tool still runs and still
    # seals -- it just writes a forgeable demo-sealed record when a real seal
    # was one interpreter away (lib/pq_reexec.py). Imported off THIS checkout,
    # never as `lib.pq_reexec`, per rules/never-system-python-for-grip.md.
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parent))
    from pq_reexec import reexec_if_incapable as _reexec

    _reexec(_Path(__file__))

    sys.exit(main())
