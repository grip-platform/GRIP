"""Compose a TTS delivery directive from the goal and from memory.

V>> 2026-09-19: *"instructions should be inferred from the goal and memory"* — and,
sharpening it, *"the reasoning should be complemented by the goal and memory"*.

The problem this closes. Steerable speech engines (OpenAI `gpt-4o-mini-tts` and
kin) take an `instructions` string that steers delivery. Hand-writing that string
per call is an adjective slot machine: a measured 12-cell sweep of four
hand-written variants across three voices moved words-per-minute only from 106.5
to 141.7, while switching engine moved far more. So the directive is composed,
not invented — from the operator's stated goal plus the audience constraints
already recorded in memory.

The memory record is the REAL input, parsed at call time, not a decorative
citation: edit the fault table and the emitted directive changes. That is the
`declared-input-must-reach-the-actor` discipline applied to prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["AudienceSpec", "Directive", "parse_audience", "compose"]

# A fault row: | **"too slow"** | consequence sentence |
_ROW = re.compile(r"^\|\s*\*\*[\"“]?(?P<fault>[^\"”*|]+)[\"”]?\*\*\s*\|\s*(?P<rule>[^|]+?)\s*\|\s*$")
_WPM = re.compile(r"words-per-minute floor of\s*(\d+)", re.I)
_NAME_CAP = re.compile(r"\*\*Cap it at (\w+)\*\*", re.I)
_WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}

# Clauses the engine responds to, keyed by the fault they answer. Kept here rather
# than in the memory file because these are ENGINE facts, not audience facts; the
# audience facts (which faults apply at all) come from memory.
_CLAUSES: dict[str, str] = {
    "try-hard": (
        "Do not perform. No drama, no suspense, no hushed or conspiratorial tone, "
        "no careful enunciation. Ordinary conversation, not delivery."
    ),
    "squeaky": "Keep a normal human register. No character voice, no cartoon pitch.",
    "slow": "Speak briskly, at a natural conversational clip. Never slow down for effect.",
    "boring": "Keep it moving. No dead air inside a sentence.",
    "name": "Use the listener's name sparingly.",
    "unnatural": "Sound like a real person mid-conversation, slightly unpolished.",
}


@dataclass(frozen=True)
class AudienceSpec:
    """Constraints for one audience, read out of a memory record."""

    faults: tuple[str, ...] = ()
    wpm_floor: int | None = None
    name_cap: int | None = None
    source: Path | None = None

    def clauses(self) -> tuple[str, ...]:
        """Engine clauses for the faults this audience actually raised."""
        hits = {key: clause for key, clause in _CLAUSES.items()
                if any(key in fault.lower() for fault in self.faults)}
        return tuple(hits.values())


@dataclass(frozen=True)
class Directive:
    """The composed result: the string to send, plus what shaped it."""

    instructions: str
    wpm_floor: int | None
    name_cap: int | None
    derived_from: tuple[str, ...] = field(default_factory=tuple)


def _fault_rows(text: str) -> tuple[str, ...]:
    matches = (_ROW.match(line) for line in text.splitlines())
    return tuple(m.group("fault").strip() for m in matches if m)


def _first_int(pattern: re.Pattern[str], text: str) -> int | None:
    m = pattern.search(text)
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    return _WORD_NUMBERS.get(raw.lower())


def parse_audience(memory_file: Path) -> AudienceSpec:
    """Read an audience spec out of a memory record.

    Raises FileNotFoundError rather than returning an empty spec: a silently
    empty audience would emit a directive with no constraints at all, which is
    exactly the unconstrained output this module exists to replace.
    """
    text = memory_file.read_text(encoding="utf-8")
    faults = _fault_rows(text)
    if not faults:
        raise ValueError(f"no fault rows found in {memory_file}; expected a | **\"fault\"** | rule | table")
    return AudienceSpec(
        faults=faults,
        wpm_floor=_first_int(_WPM, text),
        name_cap=_first_int(_NAME_CAP, text),
        source=memory_file,
    )


def compose(goal: str, audience: AudienceSpec, register: str = "") -> Directive:
    """Compose the delivery directive.

    `goal` is the operator's stated aim in their own words — it sets what the
    delivery is FOR. `audience` supplies the prohibitions, drawn from memory.
    `register` is an optional caller-supplied persona sentence.
    """
    parts: list[str] = []
    if register:
        parts.append(register.strip())
    if goal.strip():
        parts.append(f"The point of this delivery: {goal.strip()}")
    parts.extend(audience.clauses())
    if audience.wpm_floor:
        parts.append(f"Aim for roughly {audience.wpm_floor} words per minute or a little above.")

    derived = tuple(f"fault:{f}" for f in audience.faults)
    if audience.source:
        derived += (f"memory:{audience.source.name}",)
    if goal.strip():
        derived += ("goal:operator",)

    return Directive(
        instructions=" ".join(p.rstrip(".") + "." for p in parts if p.strip()),
        wpm_floor=audience.wpm_floor,
        name_cap=audience.name_cap,
        derived_from=derived,
    )
