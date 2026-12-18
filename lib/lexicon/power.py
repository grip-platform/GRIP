"""How often the behaviour detent fails a text, by simulation: no model calls.

The detent (:func:`lib.lexicon.probe.candidate_verdict`, confirmed by a second
run in ``cli._probe_candidate``) is judged here on synthetic runs, so its false
holds and its power can be stated per bank before any gate enforces:

- Each (seat, question) pair has its own chance of a right answer: most pairs
  are easy (``P_EASY``), a share ``border`` are borderline (``P_BORDER``).
- An original run and a candidate run of the SAME text are independent draws
  with those chances, which is what two runs of an identical text are.
- A loss of ``loss_points`` makes that share of the questions, chosen at
  random in each draw, wrong on every seat in the candidate: a cut loses the
  same facts on every model, and it can hit a safety question.
- The verdict is the command line's own: the pooled rule AND the safety floor
  (a safety question lost on every model that knew it), so a bank's real
  safety flags are part of its figures.
- A first-run FAIL is judged again with a second run pooled in, as the command
  line does; noise is fresh in the second run, the loss is not.

The noise model is an assumption, stated in every report. Measured null runs
(an identical candidate, ``grip-lexicon probe <slug> --candidate <source>``)
are the evidence that replaces it; this module says what a bank of a given size
can and cannot see under the stated model. The cost is draws x seats x
questions, about 200 x 3 x 36 answers per figure.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass

from . import probe

P_EASY = 0.97
P_BORDER = 0.6
BORDER_SHARE = 0.25
CONDITIONS = ("original", "kernel", "control")


@dataclass(frozen=True)
class Model:
    """The noise a simulated seat carries."""

    p_easy: float = P_EASY
    p_border: float = P_BORDER
    border: float = BORDER_SHARE


def _items(n: int, safety: frozenset = frozenset()) -> tuple[probe.Item, ...]:
    return tuple(probe.Item(f"b-{i:02d}", "c", "q", accept=(f"a{i}",), safety=i in safety)
                 for i in range(n))


def _vendor(seat: int) -> str:
    """The simulated panel is CI's own (probe.CI_SEATS), cycled past its length."""
    return probe.CI_VENDORS[seat % len(probe.CI_VENDORS)]


def _seat_chances(n: int, model: Model, rng: random.Random) -> list[float]:
    """One seat's chance of a right answer on each question."""
    return [model.p_border if rng.random() < model.border else model.p_easy for _ in range(n)]


def _answers(items, chances: list[float], lost: frozenset, rng: random.Random, condition: str) -> dict:
    """One condition's answers: the control knows nothing, the candidate has lost
    the questions in ``lost``, every other answer is a fresh draw."""
    if condition == "control":
        return dict.fromkeys((it.id for it in items), "x")
    gone = lost if condition == "kernel" else frozenset()
    return {it.id: ("x" if k in gone or rng.random() >= chances[k] else it.accept[0])
            for k, it in enumerate(items)}


def _seat_runs(items, chances: list[float], lost: frozenset, rng: random.Random,
               name: str, vendor: str) -> list[probe.Run]:
    runs = []
    for condition in CONDITIONS:
        answers = _answers(items, chances, lost, rng, condition)
        right = sum(probe.is_correct(it, answers[it.id]) for it in items)
        runs.append(probe.Run(name, vendor, condition, right, len(items), answers))
    return runs


def _probe(items, chances: list[list[float]], lost: frozenset, rng: random.Random, tag: str) -> list[probe.Run]:
    """One simulated probe: every seat, every condition."""
    runs: list[probe.Run] = []
    for s, seat_chances in enumerate(chances):
        runs += _seat_runs(items, seat_chances, lost, rng, f"s{s}{tag}", _vendor(s))
    return runs


def _verdict(items, runs) -> str:
    """The command line's verdict: the pooled rule and the safety floor."""
    pooled = probe.pooled_difference(items, runs, reps=1000, need=probe.PAIR)
    seats, vendors = probe.measured_seats(runs)
    return probe.candidate_verdict(pooled, seats, vendors, probe.lost_safety_items(items, runs))[0]


def simulate(n_items: int, seats: int, loss_points: float, draws: int = 200,
             model: Model = Model(), seed: int = 0, confirm: bool = True,
             safety: frozenset = frozenset()) -> Counter:
    """Verdict counts over ``draws`` simulated probes of one bank: ``n_items``
    questions, the indices in ``safety`` flagged as safety questions."""
    rng = random.Random(seed * 7919 + n_items * 101 + seats * 13 + int(loss_points))
    items = _items(n_items, safety)
    size = round(loss_points * n_items / 100)
    out: Counter = Counter()
    for _ in range(draws):
        chances = [_seat_chances(n_items, model, rng) for _ in range(seats)]
        lost = frozenset(rng.sample(range(n_items), size))
        runs = _probe(items, chances, lost, rng, "")
        verdict = _verdict(items, runs)
        if verdict == probe.FAIL and confirm:
            verdict = _verdict(items, runs + _probe(items, chances, lost, rng, "#2"))
        out[verdict] += 1
    return out


def report_line(name: str, items: tuple[probe.Item, ...], seats: int, draws: int, model: Model) -> str:
    """One bank: how often it holds an unchanged text, and how often it fails
    a 10-point and a 20-point loss, with the bank's own safety flags. Under 70%
    at 20 points, it says to grow."""
    n_items = len(items)
    safety = frozenset(k for k, item in enumerate(items) if item.safety)
    unchanged, ten, twenty = (simulate(n_items, seats, points, draws, model, safety=safety)
                              for points in (0, 10, 20))
    share = {name_: 100 * counts[probe.FAIL] // draws
             for name_, counts in (("0", unchanged), ("10", ten), ("20", twenty))}
    flag = "" if share["20"] >= 70 else "  <- grow this bank: it misses most 20-point losses"
    return (f"  {name:<34} {n_items:>3} q ({len(safety):>2} safety)  unchanged: FAIL {share['0']:>3}% "
            f"PASS {100 * unchanged[probe.PASS] // draws:>3}% | 10-point loss: FAIL {share['10']:>3}% "
            f"| 20-point loss: FAIL {share['20']:>3}%{flag}")
