"""The tests that choose an agent's effort level, and how a test gets harder.

A test is a folder in ``config/agent-level-tests``: ``task.json`` holds the question and the
answer key, and ``files`` holds what the agent may read. The agent sees the files and the
question, and never the key.

A test that a model passes at every level says nothing. So an outside model writes a harder
one, and a second outside model has to solve part of it before GRIP believes the key. Neither
comes from the vendor of the agent under test (``rules/exogenous-anchor-law.md``).
"""
from __future__ import annotations

import ast
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1] / "config" / "agent-level-tests"
AUTHOR, SOLVER = "xai", "gemini-carbon"
MAX_BYTES, MAX_FILES = 40_000, 4
FLAGS = re.I | re.M
NESTED = re.compile(r"[*+}]\)+[*+{]")  # a repeat of a repeat, such as (a+)+, can run for ever

WRITE = """You write tests for an AI agent. Below is a test that the agent now passes with no mistake, so it is too easy.
Write ONE new test of the same kind that is clearly harder. Hide the faults better: spread the evidence over distant parts,
use correct-looking names, and add parts that look wrong but are right. Keep the question, the form of the answer lines and the file names exactly
as they are, and add no file.

Rules:
- 8 to 12 checks. Each check has a short plain name and one Python regular expression. A right answer line matches it, with the flags IGNORECASE and MULTILINE.
- Each check needs the line marker, the place and the kind of fault, so that a vague answer does not match it.
- Every fault must be provable from the files alone.
- Use made-up people and example.com only.
- "agents" maps each agent to the checks that its own instructions cover, as the map below does. An empty list means all checks.

Answer with one JSON object and nothing else:
{"files": {"<same file names as now>": "<content>"}, "checks": {"<name>": "<pattern>"}, "agents": {"<same agents as now>": ["<check name>"]}, "perfect_answer": "<every answer line that a perfect agent writes>"}

THE QUESTION
%s

THE FILES NOW
%s

THE KEY NOW
%s

THE AGENTS NOW
%s
"""


@dataclass(frozen=True)
class Task:
    """One test. ``agents`` maps an agent to the checks that concern it, or to an empty list for all of them."""

    name: str
    folder: Path
    agents: dict
    ask: str
    checks: dict

    def wanted(self, agent: str) -> list[str]:
        return self.agents[agent] or list(self.checks)

    def missed(self, agent: str, answer: str) -> list[str]:
        """The checks that this answer fails."""
        return [name for name in self.wanted(agent) if not re.search(self.checks[name], answer, FLAGS)]

    def files(self) -> dict[str, str]:
        """What the agent may read: the path inside the test, and the text."""
        return {str(path.relative_to(self.folder)): path.read_text(encoding="utf-8") for path in sorted(self.folder.rglob("*")) if path.is_file()}


def load_tasks(folder: Path = TESTS) -> list[Task]:
    """Every test in the folder, by name."""
    keys = ((path, json.loads(path.read_text(encoding="utf-8"))) for path in sorted(folder.glob("*/task.json")))
    return [Task(path.parent.name, path.parent / "files", key["agents"], key["ask"], key["checks"]) for path, key in keys]


def faults_in(draft: dict, names: list[str], agents: dict) -> list[str]:
    """Why a new test must not be used, or nothing. A model wrote it, so nothing in it is trusted."""
    files, checks, perfect = draft.get("files"), draft.get("checks"), draft.get("perfect_answer")
    if not (isinstance(files, dict) and isinstance(checks, dict) and isinstance(perfect, str) and files and checks):
        return ["the answer is not a test"]
    wrong = [f"unexpected file {name!r}" for name in files if name not in names]
    wrong += ["too large"] if len(files) > MAX_FILES or sum(len(str(text)) for text in files.values()) > MAX_BYTES else []
    wrong += [] if 8 <= len(checks) <= 12 else [f"{len(checks)} checks, and 8 to 12 were asked for"]
    return wrong + _bad_code(files) + _bad_checks(checks, perfect) + _bad_agents(draft.get("agents"), agents, checks)


def _bad_agents(new, old: dict, checks: dict) -> list[str]:
    """An agent must not be marked down for a fault that is outside its job."""
    if not isinstance(new, dict) or set(new) != set(old):
        return ["the agents are not the same as before"]
    wrong = [f"{name} gets a check that does not exist" for name, mine in new.items() if set(mine) - set(checks)]
    return wrong + [f"{name} lost its own list of checks" for name, mine in old.items() if mine and not new[name]]


def _bad_code(files: dict) -> list[str]:
    wrong = []
    for name, text in files.items():
        try:
            ast.parse(text if name.endswith(".py") else "")
        except (SyntaxError, ValueError) as error:
            wrong.append(f"{name} is no valid Python: {error}")
    return wrong


def _bad_checks(checks: dict, perfect: str) -> list[str]:
    wrong = [f"check {name!r} may run for ever" for name, pattern in checks.items() if len(pattern) > 400 or NESTED.search(pattern)]
    for name, pattern in ({} if wrong else checks).items():
        try:
            if re.search(pattern, "", FLAGS):
                wrong.append(f"check {name!r} accepts an empty answer")
            elif not re.search(pattern, perfect, FLAGS):
                wrong.append(f"check {name!r} fails the author's own answer")
        except re.error as error:
            wrong.append(f"check {name!r} is no pattern: {error}")
    return wrong


def _call(seat: str, prompt: str) -> str:
    """One answer from an outside model. Raises RuntimeError when the seat does not answer in full."""
    from lib.sovereign_council import provider_call
    reply = provider_call(seat, [{"role": "user", "content": prompt}], time.time(), max_tokens=32_000, timeout=600)
    if not reply["ok"] or reply.get("truncated"):
        raise RuntimeError(f"{seat} gave no full answer: {reply['text'][:120]}")
    return reply["text"]


def harder_test(task: Task, call=_call) -> dict:
    """A harder test of the same kind as ``task``. Raises RuntimeError when the outside models do not produce a sound one."""
    files = task.files()
    shown = "\n\n".join(f"--- {name}\n{text}" for name, text in files.items())
    text = call(AUTHOR, WRITE % (task.ask, shown, json.dumps(task.checks, indent=1), json.dumps(task.agents, indent=1)))
    try:
        draft, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])  # a model may add words after the object
    except ValueError as error:
        raise RuntimeError(f"{AUTHOR} did not answer with JSON: {error}") from error
    if wrong := faults_in(draft, list(files), task.agents):
        raise RuntimeError(f"{AUTHOR} wrote an unsound test: {'; '.join(wrong[:3])}")
    solved = call(SOLVER, f"{task.ask}\n\n" + "\n\n".join(f"--- {name}\n{content}" for name, content in draft["files"].items()))
    right = sum(bool(re.search(pattern, solved, FLAGS)) for pattern in draft["checks"].values())
    if right * 2 < len(draft["checks"]):
        raise RuntimeError(f"{SOLVER} confirmed only {right} of {len(draft['checks'])} checks, so the key may be wrong")
    return {"agents": draft["agents"], "ask": task.ask, "checks": draft["checks"], "files": draft["files"],
            "written_by": AUTHOR, "confirmed_by": f"{SOLVER}, {right} of {len(draft['checks'])} checks"}
