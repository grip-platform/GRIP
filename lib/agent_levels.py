#!/usr/bin/env python3
"""Every agent's effort level and the reason for it, read from the agents' own files.

Claude Code reads ``effort`` in an agent file. GRIP adds two lines beside it, so that a level
never stands there without a reason again: ``effort_reason``, and ``effort_until`` for an agent
at ``max``. There is no second list to keep equal. ``bin/grip-agent-levels`` prints the table.

Usage: grip-agent-levels [AGENT] [--check] [--agents DIR]
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

LEVELS = ("low", "medium", "high", "xhigh", "max")
ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class AgentLevel:
    name: str
    path: Path
    level: str = ""
    reason: str = ""
    until: datetime.date | None = None


def _frontmatter(path: Path) -> dict:
    """The settings at the top of an agent file, or {} for a file that has none."""
    parts = path.read_text(encoding="utf-8").split("---\n", 2)
    return yaml.safe_load(parts[1]) or {} if len(parts) == 3 and not parts[0].strip() else {}


def _date(value) -> datetime.date | None:
    """A date as YAML gives it, or None for anything else."""
    return value if isinstance(value, datetime.date) else None


def read_levels(agents: Path) -> list[AgentLevel]:
    """Every agent in the folder and its subfolders, by name."""
    found = ((path, _frontmatter(path)) for path in sorted(agents.rglob("*.md")))
    return sorted((AgentLevel(str(top["name"]), path, str(top.get("effort") or ""), str(top.get("effort_reason") or ""), _date(top.get("effort_until")))
                   for path, top in found if top.get("name")), key=lambda agent: agent.name)


def problems(levels: list[AgentLevel]) -> list[str]:
    """What a pull request must not add: a level that is unknown, or has no reason, or a max with no end."""
    named = [agent for agent in levels if agent.level]
    return ([f"{a.name}: '{a.level}' is no effort level, use one of {', '.join(LEVELS)}" for a in named if a.level not in LEVELS]
            + [f"{a.name}: {a.level} has no effort_reason, so nobody can tell why" for a in named if not a.reason.strip()]
            + [f"{a.name}: max needs an effort_until date, such as 2027-03-31" for a in named if a.level == "max" and not a.until])


def ended(levels: list[AgentLevel], today: datetime.date) -> list[str]:
    """Agents whose time at max is over. A warning for the owner, never a failed check on somebody's pull request."""
    return [f"{a.name}: max ended on {a.until}, so set it to high or give it a new reason and date"
            for a in levels if a.level == "max" and a.until and a.until < today]


def default_level(root: Path = ROOT) -> str:
    """The level of an agent that names none."""
    settings = json.loads((root / "settings.json").read_text(encoding="utf-8"))
    return settings.get("env", {}).get("CLAUDE_CODE_SUBAGENT_EFFORT", "the level of the session")


def table(levels: list[AgentLevel], default: str) -> str:
    """One line for each agent: its name, its level and why."""
    order = {level: at for at, level in enumerate(reversed(LEVELS))}
    rows = [(a.name, a.level or default, (a.reason or "Names no level, so it gets the default.") + (f" Until {a.until}." if a.until else ""))
            for a in sorted(levels, key=lambda a: (order.get(a.level or default, 9), not a.level, a.name))]
    width = max((len(name) for name, _, _ in rows), default=0)
    return "\n".join(f"{name:{width}}  {level:6}  {why}" for name, level, why in rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grip-agent-levels", description="Show every agent's effort level and the reason for it")
    parser.add_argument("agent", nargs="?", help="show this agent only")
    parser.add_argument("--check", action="store_true", help="exit 1 when a level is unknown, has no reason, or is a max with no end date")
    parser.add_argument("--agents", type=Path, default=ROOT / "agents", help="folder with the agent files")
    args = parser.parse_args(argv)
    levels = [a for a in read_levels(args.agents) if args.agent in (None, a.name)]
    if not levels:
        print(f"no agent is named {args.agent}" if args.agent else f"no agents in {args.agents}", file=sys.stderr)
        return 2
    wrong = problems(levels)
    if not args.check:
        print(table(levels, default_level()))
    for line in wrong + ended(levels, datetime.date.today()):
        print(line, file=sys.stderr)
    return 1 if args.check and wrong else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # the reader, such as `head`, has seen enough
        os._exit(0)
