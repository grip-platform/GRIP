#!/usr/bin/env python3
"""lib/meeting_minds.py -- /meeting-minds, GRIP's planning council (ultrathink++).

V>> 2026-12-11: "/connect should have 3-5 different coding models producing the
work, which is planned first via an /ultrareason /council /round-table ... The
reasoning-part of /connect should be called `/meeting-minds`. ultrathink++",
and "we can't afford to have a multi-llm council rest on one answer".

THE SHAPE. Every step composes code GRIP already runs; nothing is forked.
  1. Ground   the question in GRIP's own records: lib/ultrareason's /recall and
              moat grounding, as path-and-title lines. An outage is recorded,
              and the meeting goes on without them.
  2. Advise   one registry seat sharpens the question
              (sovereign_council.consult_advisor and _seat_prompt). A dead
              advisor leaves the question as it was, and the seal says why.
  3. Debate   four minds from four vendors answer in parallel, then test each
              other's answers (lib/ultrathink_trio.deliberate): Fable 5.2,
              GPT-6 Astra, Gemini 4 Carbon and Kimi K3.1 Pro, each on its own
              fallback ladder, under the trio's vendor-disjointness guard.
  4. Quorum   at least three substantive answers, or the meeting is refused
              before a judge is paid and before a meeting record is sealed.
  5. Judge    a registry seat whose vendor sat in no mind, which is never
              Anthropic and never the advisor, picks the strongest mind
              (sovereign_council.judge). A judge that fails hands the verdict
              to the next one that qualifies.
  6. Seal     the prompt the minds saw, each mind's position and tests, and the
              verdict become one council record with an IDR leaf
              (sovereign_council.seal); `grip-sovereign-council --verify <sha>`
              checks it. The trio's own record seals the raw debate.

The minds are seated by benchmark, as read on 2026-12-11: Terminal-Bench 2.1
puts Fable 5.2 at 65.8%, Gemini 4 Carbon at 64.5%, GPT-6.2 Astra at 62.1% and
Kimi K3.1 Pro at 59.7%; ARC-AGI-2 puts GPT-6.2 Astra first at 95.8%.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import sovereign_council as sc  # noqa: E402
from lib import ultrathink_trio as trio  # noqa: E402
from lib.roundtable import RoundtableError, RoundtableUnavailableError  # noqa: E402

DEFAULT_MINDS = ("fable", "astra", "carbon", "kimi")
QUORUM = 3

#: Registry seats that may judge, in order. The first whose vendor sat in no
#: mind, and which did not advise, judges.
JUDGES = ("xai", "qwen", "gemini-argon", "deepseek")
#: Registry seats that may advise, in order. The advisor never judges.
ADVISORS = ("gemini-argon", "qwen", "xai")

EXIT_REFUSED = 2
#: Sealed, but no judge that qualified returned a usable verdict.
EXIT_NO_VERDICT = 3
EXIT_USAGE = 64


class MeetingRefused(RoundtableUnavailableError):
    """The meeting could not stand as a council: too few minds answered, or no
    registry judge was vendor-disjoint. No meeting record is sealed."""


@dataclass
class MeetingResult:
    """One meeting: what the minds saw, what each said, and the sealed verdict."""

    question: str
    seated_prompt: str
    grounding: dict
    advisor: dict
    minds: dict
    positions: dict
    falsifications: dict
    degraded: list
    judge: str
    verdict: dict
    sha256: str
    idr_leaf_id: Optional[str]
    trio_sha256: str
    trio_record_path: str
    brief: str
    quorum: int = QUORUM

    def to_dict(self) -> dict:
        return asdict(self)


# --- 1. ground ----------------------------------------------------------------

#: How much of GRIP's own record travels with a question. "auto", the default, decides for
#: itself (V>> 2026-12-14: "GRIP should infer when to add --no-ground without having to ask
#: me"); "on" shares every record grounding finds; "off" shares none.
GROUND_MODES = ("auto", "on", "off")

#: The record kinds "auto" may share, and then only a file that is on GRIP's main branch in
#: plain text (published_paths): doctrine that was reviewed before it landed. Memory notes,
#: HAL's notes and signed decision records never qualify. Nor does a local, untracked or
#: encrypted file in a shared folder, because its title can name a person, a client or a
#: private matter: docs/ held gitignored local files when this was written (2026-12-14).
SHAREABLE_KINDS = frozenset({"skill", "rule", "doc"})

#: The branch whose plain-text files count as reviewed.
MAIN_REF = "origin/main"

#: How the prompt says that no record of GRIP's rides with the question. The line is
#: inside the prompt both seals hash, so an outage stays distinguishable from a
#: question no record matched, or from grounding never asked for (GRIP#10664 review).
_NO_GROUNDING = "\n\n[GROUNDING: {outcome}]"

#: What the minds read when no record may be shared, whether nothing matched or every match
#: stayed home: they never learn that private records exist, nor how many. The note keeps
#: the counts by kind for the operator (GRIP#10687 review).
_NOTHING_SHAREABLE = "no record of GRIP's that may be shared matched the question"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _stayed(held: Counter) -> str:
    """What stayed on this machine, by kind, for the prompt and the note."""
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(held.items()))
    return f"{_plural(sum(held.values()), 'record')} stayed on this machine: {kinds}"


def _grounding_block(lines: list) -> str:
    return ("\n\n[GROUNDING -- GRIP's own records that may bear on this, from /recall and the moat]\n"
            + "\n".join(lines) + "\n[/GROUNDING]\n"
            "Use a record only where it bears on the question, and say which one.")


def not_grounded(outcome: str, error: str = "", held: int = 0, said: str = "") -> tuple[str, dict]:
    """The prompt line and the note for a meeting that carries no grounding records. The
    prompt says ``said`` when the note's outcome holds what the minds must not read."""
    return _NO_GROUNDING.format(outcome=said or outcome), {"facts": 0, "held_back": held,
                                                           "outcome": outcome, "error": error}


def _detail(exc: Exception) -> tuple[str, str]:
    """An exception as its type, for the prompt, and its type and message, for the note."""
    return type(exc).__name__, f"{type(exc).__name__}: {exc}"[:200]


def question_is_sensitive(question: str) -> bool:
    """True when the public redaction shield would hide anything in the question. Raises
    when the shield cannot load, so the caller can say so (GRIP#10687 review)."""
    from lib.redaction_shield import PROFILE_PUBLIC, Shield, load_denylist

    return bool(Shield(load_denylist(), profile=PROFILE_PUBLIC).verify(question))


#: The tree modes of a regular file. A link (120000) or a submodule (160000) on main is never
#: shared, because its title would come from somewhere else.
_PLAIN_MODES = frozenset({"100644", "100755"})


class _MainUnreadable(RuntimeError):
    """GRIP's main branch could not be read. The cause is the error git gave."""


def _check_mode(mode: str) -> None:
    """Raise on an unknown grounding mode, so a misspelt one can never skip the shield."""
    if mode not in GROUND_MODES:
        raise ValueError(f"ground mode is one of {', '.join(GROUND_MODES)}, not {mode!r}")


def _regular_files(listing: str) -> set:
    """The regular files in ``git ls-tree -r -z`` output: no links, no submodules."""
    rows = (entry.split("\t", 1) for entry in listing.split("\0") if "\t" in entry)
    return {name for meta, name in rows if meta.split(" ", 1)[0] in _PLAIN_MODES}


def published_paths(paths) -> set:
    """The paths that are regular files on GRIP's main branch, in plain text, and the same on
    disk as on main. The recall index reads titles from disk, so a file edited here could
    carry words that were never reviewed (GRIP#10688). Raises when git cannot answer.
    Pathspecs are literal, so a path that looks like pathspec magic matches nothing, and
    git-crypt paths leave before the diff, which would otherwise run their filter."""
    from lib import connect_check as chk
    from lib.claude_dir import get_claude_dir

    wanted = sorted({str(path) for path in paths if path})
    if not wanted:
        return set()
    root = get_claude_dir()
    listed = chk.git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", MAIN_REF, "--", *wanted)
    on_main = _regular_files(listed) & set(wanted)
    plain = sorted(on_main - set(chk.git_crypt_paths(root, sorted(on_main), source=MAIN_REF)))
    if not plain:
        return set()
    edited = chk.git(root, "-c", "core.fsmonitor=false", "--literal-pathspecs", "diff", "--name-only",
                     "--no-renames", "-z", MAIN_REF, "--", *plain)
    return set(plain) - set(filter(None, edited.split("\0")))


def _shield_hold(question: str, sensitive: Optional[Callable]):
    """The not-grounded result when the question must share nothing, else None. A shield
    that cannot run lets no record travel and says so, so an outage never reads as a
    private question in the sealed record (GRIP#10687 review)."""
    try:
        flagged = (sensitive or question_is_sensitive)(question)
    except Exception as exc:  # noqa: BLE001 -- fail closed, and name why
        name, detail = _detail(exc)
        return not_grounded(f"held back: the redaction shield could not run ({name})", detail)
    return (not_grounded("held back: the question names something the redaction shield hides")
            if flagged else None)


def _search(question: str, grounder: Optional[Callable]):
    """(facts, None), or ([], the not-grounded result) when /recall or the moat is down."""
    from lib.ultrareason import _default_ground

    try:
        return (grounder or _default_ground)(question, None).get("facts", []), None
    except Exception as exc:  # noqa: BLE001 -- grounding fails open: the meeting goes on
        name, detail = _detail(exc)
        return [], not_grounded(f"unavailable ({name}); the minds answer without GRIP's records",
                                detail)


def _shareable(facts: list, mode: str, published: Optional[Callable]) -> set:
    """The indexes of the facts that may travel under ``mode``. Raises _MainUnreadable for
    any failure inside the ``published`` check, whose only job is reading main, and any
    other error for a record it cannot check (GRIP#10693)."""
    if mode == "on":
        return set(range(len(facts)))
    doctrine = {index: fact.get("path") for index, fact in enumerate(facts)
                if fact.get("type") in SHAREABLE_KINDS}
    try:
        on_main = (published or published_paths)(list(doctrine.values()))
    except Exception as exc:  # noqa: BLE001 -- the caller names it: main could not be read
        raise _MainUnreadable(str(exc)) from exc
    return {index for index, path in doctrine.items() if path in on_main}


def _grounded(facts: list, keep: set) -> tuple[str, dict]:
    """The block and the note, sharing the facts whose indexes are in ``keep``."""
    if not facts:
        return not_grounded("no record of GRIP's matched the question", said=_NOTHING_SHAREABLE)
    from lib.ultrareason import _fact_line

    shared = [fact for index, fact in enumerate(facts) if index in keep]
    held = Counter(str(fact.get("type") or "record")
                   for index, fact in enumerate(facts) if index not in keep)
    if not shared:
        return not_grounded(f"no record shared; {_stayed(held)}", held=sum(held.values()),
                            said=_NOTHING_SHAREABLE)
    outcome = f"{_plural(len(shared), 'record')} shared" + (f"; {_stayed(held)}" if held else "")
    return _grounding_block([_fact_line(fact) for fact in shared]), {
        "facts": len(shared), "held_back": sum(held.values()), "outcome": outcome, "error": ""}


def ground(question: str, grounder: Optional[Callable] = None, *, mode: str = "auto",
           sensitive: Optional[Callable] = None,
           published: Optional[Callable] = None) -> tuple[str, dict]:
    """The grounding block for ``question`` under ``mode``, and a note of what it held.

    "auto" shares no record when the redaction shield flags the question or cannot run,
    and otherwise only SHAREABLE_KINDS that are regular files on GRIP's main branch, in
    plain text and unchanged on disk. The note's outcome is one of:

    - "not requested";
    - "held back: ...": the shield flagged the question or could not run, main could
      not be read, or a record could not be checked;
    - "unavailable (Type); ...": grounding fails open, and the meeting goes on;
    - "no record of GRIP's matched the question";
    - "no record shared; N records stayed on this machine: kind count, ...";
    - "N records shared", with the same tail when any stayed.

    A step that could not run is named by its exception type in the prompt, and in full
    in the note.
    The counts of what stayed on this machine are in the note only, never in the prompt.
    An unknown mode raises, so a misspelt one can never skip the shield.
    """
    _check_mode(mode)
    if mode == "off":
        return not_grounded("not requested")
    held_back = _shield_hold(question, sensitive) if mode == "auto" else None
    if held_back:
        return held_back
    facts, down = _search(question, grounder)
    if down:
        return down
    try:
        keep = _shareable(facts, mode, published)
    except _MainUnreadable as exc:  # share nothing, and say why
        name, detail = _detail(exc.__cause__ or exc)
        return not_grounded(f"held back: {MAIN_REF} could not be read ({name})", detail, len(facts))
    except Exception as exc:  # noqa: BLE001 -- a record that cannot be checked is never shared
        name, detail = _detail(exc)
        return not_grounded(f"held back: the records could not be checked ({name})", detail, len(facts))
    return _grounded(facts, keep)


# --- 2. advise ----------------------------------------------------------------


def pick_advisor(advisors=ADVISORS) -> str:
    """The first advisor the council's registry can call."""
    for name in advisors:
        if name in sc.REGISTRY:
            return name
    raise MeetingRefused(f"no advisor among {', '.join(advisors)} is in the council registry")


def advise(prompt: str, advisor: str, consult: Optional[Callable] = None) -> tuple[str, dict]:
    """The prompt the minds will see, sharpened by ``advisor``, and the advisor's
    attribution for the seal. A dead advisor leaves the prompt as it was."""
    try:
        res = (consult or sc.consult_advisor)(prompt, advisor, time.time())
    except Exception as exc:  # noqa: BLE001 -- an advisor helps and gates nothing
        now = time.time()
        res = {"name": advisor, "model": "", "ok": False, "start": now, "end": now,
               "text": f"{type(exc).__name__}: {exc}"}
    return sc._seat_prompt(prompt, advisor, res), sc._advisor_meta(res)


# --- 4. quorum ----------------------------------------------------------------------


def require_quorum(debate, quorum: int) -> None:
    """Refuse a meeting that fewer than ``quorum`` minds answered substantively."""
    answered = len(debate.positions)
    if answered >= quorum:
        return
    degraded = ", ".join(debate.degraded) or "none"
    raise MeetingRefused(
        f"only {answered} of {len(debate.seats_requested)} minds answered and a meeting "
        f"needs {quorum} (degraded: {degraded}); no judge was asked and no meeting "
        "record was sealed", advisors=debate.attempts)


# --- who wrote what -----------------------------------------------------------------


def _rung(seat: str, label: str):
    """The ladder rung behind ``label``, or None when the seat has no such rung."""
    return next((rung for rung in trio.LADDER.get(seat, ()) if rung.label == label), None)


def _writers(seat: str, debate) -> list:
    """The rungs that wrote one mind's part: round 1's, then round 2's when the mind
    fell to another rung for its tests (GRIP#10664 review). A label no ladder holds
    refuses the meeting, because the judge's vendor check needs every writer's maker."""
    labels = [debate.rung_per_seat.get(seat, "")]
    second = debate.rung_round2.get(seat)
    if second and second != labels[0]:
        labels.append(second)
    rungs = [_rung(seat, label) for label in labels]
    if None in rungs:
        raise MeetingRefused(f"the {seat} mind answered on a rung no ladder names: {labels}")
    return rungs


def contributing_vendors(debate) -> set:
    """Every maker whose model wrote any part of the debate, in either round."""
    return {rung.vendor for seat in debate.positions for rung in _writers(seat, debate)}


# --- 5. judge -----------------------------------------------------------------------


def judge_candidates(seated_vendors, advisor: str, judges=JUDGES) -> list:
    """Registry judges whose vendor wrote no part of the debate, never Anthropic, never
    the advisor: the verifier is never the author (rules/exogenous-anchor-law.md)."""
    taken = set(seated_vendors) | {"anthropic"}
    return [name for name in judges
            if name != advisor and name in sc.REGISTRY
            and trio.model_vendor(sc.REGISTRY[name][1]) not in taken]


def usable_verdict(verdict: dict, results: list) -> bool:
    """A verdict counts only when the judge answered in full and its pick names a mind
    of this meeting. An unparsed, cut-off or stray reply does not (GRIP#10664 review)."""
    if not verdict.get("judge_ok") or verdict.get("judge_truncated"):
        return False
    best = str(verdict.get("best", "")).lower()
    names = {r["name"].lower() for r in results}
    names |= {model.lower() for r in results for model in r.get("models", [r["model"]])}
    return any(name and name in best for name in names)


def judge_meeting(prompt: str, results: list, candidates: list,
                  judge_fn: Callable) -> tuple[str, dict]:
    """The first candidate whose verdict is usable. When none is, the last candidate's
    verdict stands, marked unusable, and the seal records it as the judge returned it."""
    if not candidates:
        raise MeetingRefused("no registry judge is vendor-disjoint from the minds and the advisor")
    for name in candidates:
        verdict = dict(judge_fn(prompt, results, name))
        verdict["usable"] = usable_verdict(verdict, results)
        if verdict["usable"]:
            break
    return name, verdict


# --- the panel the judge reads and the seal holds ---------------------------------


def _mind_text(seat: str, debate, writers: list) -> str:
    """One mind's whole contribution, each part named by the model that wrote it, with
    the debate record it came from, so the seal keeps the authorship of each round."""
    lines = [f"[debate record: ultrathink-trio {debate.sha256}]",
             f"POSITION (round 1, written by {writers[0].model}):", debate.positions[seat]]
    tests = debate.falsifications.get(seat) or {}
    if tests:
        lines += ["", f"ITS TESTS OF THE OTHER MINDS (round 2, written by {writers[-1].model}):"]
        lines += [f"=== {other} ===\n{text}" for other, text in tests.items()]
    return "\n".join(lines)


def panel(debate) -> list:
    """The minds as council speaker results. A latency the trio measured becomes the
    seal's timing; a mind with none gets no timing, never an invented one."""
    out = []
    for seat in debate.positions:
        writers = _writers(seat, debate)
        result = {"name": seat, "model": writers[0].model, "ok": True,
                  "text": _mind_text(seat, debate, writers),
                  "models": [rung.model for rung in writers]}
        seconds = debate.latencies.get(seat)
        if isinstance(seconds, (int, float)):
            result.update(start=0.0, end=float(seconds))
        out.append(result)
    return out


def _verdict_header(judge: str, verdict: dict) -> str:
    if not verdict.get("usable"):
        return (f"MEETING OF MINDS -- the judge ({judge}) returned no usable verdict; "
                "weigh the minds yourself.")
    return (f"MEETING OF MINDS -- judged by {judge} ({verdict.get('judge_model', '?')}), "
            f"exogenous to every mind: strongest mind = {verdict.get('best', '?')}.\n"
            f"Judge's synthesis: {verdict.get('synthesis', '')}")


# --- the meeting ------------------------------------------------------------------


def _validate(question: str, minds, quorum: int, ground_mode: str = "auto") -> list:
    order = list(minds)
    _check_mode(ground_mode)
    if not question.strip():
        raise ValueError("a meeting needs a question")
    unknown = [mind for mind in order if mind not in trio.LADDER]
    if unknown:
        raise ValueError(f"unknown mind(s): {', '.join(unknown)}; "
                         f"known: {', '.join(sorted(trio.LADDER))}")
    if len(set(order)) != len(order):
        raise ValueError("a mind may sit once")
    if not 2 <= quorum <= len(order):
        raise ValueError(f"quorum is between 2 and the number of minds ({len(order)})")
    return order


def convene(question: str, *, context: str = "", minds=DEFAULT_MINDS, rounds: int = 2,
            quorum: int = QUORUM, ground_mode: str = "auto", transports=None,
            sensitive: Optional[Callable] = None, published: Optional[Callable] = None,
            grounder: Optional[Callable] = None, consult: Optional[Callable] = None,
            judge_fn: Optional[Callable] = None, seal_fn: Optional[Callable] = None,
            record_dir=None, idr_path=None) -> MeetingResult:
    """Hold one meeting: ground, advise, debate, check the quorum, judge, seal.

    ``transports``, ``grounder``, ``consult``, ``judge_fn`` and ``seal_fn``
    replace the live calls; tests inject them so nothing reaches a network.
    """
    order = _validate(question, minds, quorum, ground_mode)
    framed = question + (f"\n\n[CONTEXT]\n{context}\n[/CONTEXT]" if context else "")
    block, grounding = ground(question, grounder, mode=ground_mode, sensitive=sensitive,
                              published=published)
    advisor = pick_advisor()
    seated, advisor_meta = advise(framed + block, advisor, consult)
    debate = trio.deliberate(seated, seats=order, rounds=rounds, transports=transports,
                             session_fable=False, record_dir=record_dir, idr_path=idr_path)
    require_quorum(debate, quorum)
    results = panel(debate)
    judge, verdict = judge_meeting(seated, results,
                                   judge_candidates(contributing_vendors(debate), advisor),
                                   judge_fn or sc.judge)
    record, sha = (seal_fn or sc.seal)(seated, results, verdict, advisor=advisor_meta)
    minds_used = {seat: {"rung": debate.rung_per_seat.get(seat, ""),
                         "round2": debate.rung_round2.get(seat, ""),
                         "vendor": debate.vendors.get(seat, "")} for seat in debate.positions}
    return MeetingResult(
        question=question, seated_prompt=seated, grounding=grounding, advisor=advisor_meta,
        minds=minds_used, positions=debate.positions, falsifications=debate.falsifications,
        degraded=debate.degraded, judge=judge, verdict=verdict, sha256=sha,
        idr_leaf_id=record.get("idr_id"), trio_sha256=debate.sha256,
        trio_record_path=debate.record_path,
        brief=_verdict_header(judge, verdict) + "\n\n" + debate.synthesis_prompt, quorum=quorum)


# --- footer and CLI ---------------------------------------------------------------


def render_footer(result: MeetingResult) -> str:
    """The card under the brief: which rung each mind ended on, who judged, the seals."""
    lines = ["┌─ /meeting-minds ─────────────────────────────────"]
    lines += [f"│ {seat:<9}: {info['rung']} ({info['vendor']})"
              + (f", round 2 on {info['round2']}" if info.get('round2') not in ('', info['rung']) else "")
              for seat, info in result.minds.items()]
    lines.append(f"│ quorum   : {len(result.minds)} answered, {result.quorum} needed"
                 + (f"; degraded: {', '.join(result.degraded)}" if result.degraded else ""))
    grounded = result.grounding
    lines.append(f"│ grounding: {grounded['outcome']}"
                 + (f" -- {grounded['error']}" if grounded.get("error") else ""))
    adv = result.advisor
    lines.append(f"│ advisor  : {adv['name']} / {adv.get('model') or '?'}"
                 + ("" if adv.get("ok") else f" -- failed: {adv.get('error', '')[:80]}"))
    lines.append(f"│ judge    : {result.judge} -- best: {result.verdict.get('best', '?')}"
                 + ("" if result.verdict.get("usable") else " (no usable verdict)"))
    lines.append(f"│ seal     : {result.sha256[:16]}  verify: grip-sovereign-council --verify {result.sha256}")
    lines.append(f"│ debate   : {result.trio_record_path}")
    lines.append("└" + "─" * 50)
    return "\n".join(lines)


def _parse_args(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="grip-meeting-minds",
        description="Ground, advise, debate across four vendors, judge exogenously, seal.")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--minds", default=",".join(DEFAULT_MINDS),
                        help="comma-separated seats from lib/ultrathink_trio.LADDER")
    parser.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    parser.add_argument("--quorum", type=int, default=QUORUM,
                        help="substantive answers a meeting needs (default 3)")
    sharing = parser.add_mutually_exclusive_group()
    sharing.add_argument("--ground", dest="ground_mode", action="store_const", const="on",
                         help="share every record grounding finds, memory notes and decision "
                              "records included (the default decides for itself)")
    sharing.add_argument("--no-ground", dest="ground_mode", action="store_const", const="off",
                         help="share no record of GRIP's with the minds")
    parser.set_defaults(ground_mode="auto")
    parser.add_argument("--context-file", help="text every mind reads with the question")
    parser.add_argument("--json", action="store_true", help="print the whole result as JSON")
    return parser.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    context = Path(args.context_file).read_text(encoding="utf-8") if args.context_file else ""
    try:
        result = convene(" ".join(args.question), context=context,
                         minds=[m.strip() for m in args.minds.split(",") if m.strip()],
                         rounds=args.rounds, quorum=args.quorum,
                         ground_mode=args.ground_mode)
    except ValueError as exc:
        print(f"grip-meeting-minds: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except RoundtableError as exc:
        print(f"grip-meeting-minds: refused -- {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.brief)
    print(render_footer(result), file=sys.stderr)
    return 0 if result.verdict.get("usable") else EXIT_NO_VERDICT


if __name__ == "__main__":
    # A meeting seals a council record and an IDR leaf. The shebang need not
    # name an interpreter that can dual-sign, so re-exec into one first, as
    # lib/ultrathink_trio.py does (rules/never-system-python-for-grip.md).
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parent))
    from pq_reexec import reexec_if_incapable as _reexec

    _reexec(_Path(__file__))

    sys.exit(main())
