#!/usr/bin/env python3
"""Let each agent's effort level follow what a test shows.

V>> asked for this on 2026-12-14: the levels should improve and adjust themselves by learning,
both ways, with brakes (``docs/agent-effort-levels.md``). One round, once a week:

1. An agent is tested only when its file, its model or its test changed, or when a lower level
   passed once and must pass again.
2. It answers the test three times at its own level, one level up and one level down. The agent
   never sees the answer key, and it never writes one.
3. Its level goes up when the higher level finds something that this level keeps missing. It
   goes down when the lower level did as well in two rounds, on a test that this model can fail.
   What both levels keep missing is reported: more thinking does not help, so a person looks at
   the agent's instructions and at the answer key.
4. A test that a model passes at every level says nothing, so an outside model writes a harder
   one (``lib/agent_level_tests.py``).
5. A new level is one line in the agent's file. It goes into a pull request with the numbers,
   and so does a new test. The outside council reviews them, and one revert undoes them.

The brakes: no rule can choose ``max``, a level moves one step at a time, a weekly token limit
ends the round, and ``bin/grip-agent-level-loop stop`` ends it before the next call to Claude.

Usage: grip-agent-level-loop {run [--agent NAME] [--tell] | status | stop | start}
"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.agent_level_tests import Task, harder_test, load_tasks  # noqa: E402
from lib.agent_levels import ended, read_levels  # noqa: E402
from lib.claude_dir import get_claude_dir  # noqa: E402
from lib.file_lock import locked_append  # noqa: E402

STEPS = ("low", "medium", "high", "xhigh")  # max is not here, so no rule below can choose it
RUNS = 3
WEEKLY_TOKENS = 400_000
READ_ONLY = ("Read", "Grep", "Glob")
REPO, BRANCH = "grip-platform/GRIP", "agent-levels/"


# ── The runs ─────────────────────────────────────────────────────────────────

@dataclass
class Run:
    at: str
    agent: str
    task: str
    fingerprint: str
    round: str
    level: str
    model: str
    missed: list
    tokens: int


@dataclass(frozen=True)
class Agent:
    name: str
    path: Path
    level: str
    model: str
    tools: tuple
    prompt: str = field(repr=False)


def load_agent(name: str, agents: Path = ROOT / "agents") -> Agent:
    """One agent as Claude Code reads it: its level, model, tools and instructions."""
    (found,) = [a for a in read_levels(agents) if a.name == name]
    top, body = found.path.read_text(encoding="utf-8").split("---\n", 2)[1:]
    settings = yaml.safe_load(top)
    tools = settings.get("tools") or []
    tools = tools if isinstance(tools, list) else [t.strip() for t in str(tools).split(",")]
    return Agent(name, found.path, found.level, str(settings.get("model") or "sonnet"), tuple(t for t in READ_ONLY if t in tools), body.strip())


def fingerprint(agent: Agent, task: Task, model: str) -> str:
    """Changes when the instructions, the real model or the test change, and not when the level does."""
    parts = [agent.prompt, ",".join(agent.tools), model, task.ask, json.dumps(task.checks, sort_keys=True), ",".join(task.wanted(agent.name))]
    parts += [name + text for name, text in task.files().items()]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def claude_env() -> dict:
    """The environment for one headless Claude: the subscription through GRIP's wire when it answers, and no setting of this session."""
    from lib.sovereign_council import _wire_anthropic_env
    env = {k: v for k, v in os.environ.items() if k == "CLAUDE_CONFIG_DIR" or not k.startswith("CLAUDE")}
    env.pop("ANTHROPIC_API_KEY", None)  # a usage cap must never turn into spend on the paid key
    env.setdefault("CLAUDE_CONFIG_DIR", str(get_claude_dir()))
    return _wire_anthropic_env({"family": "anthropic"}, env)


def ask_claude(prompt: str, question: str, model: str, level: str, tools: tuple, folder: Path) -> dict:
    """One answer from Claude on the subscription, with none of this session's settings. Raises when it fails."""
    names = ",".join(tools)
    argv = ["claude", "-p", "--model", model, "--effort", level, "--system-prompt", prompt, "--tools", names, "--setting-sources", "project",
            "--strict-mcp-config", "--output-format", "json", *(["--allowedTools", names] if names else []), "--", question]  # "--", or a list flag swallows the question
    done = subprocess.run(argv, cwd=folder, env=claude_env(), capture_output=True, text=True, timeout=900)
    if not done.stdout.lstrip().startswith("{"):
        raise RuntimeError(f"claude exited {done.returncode} with no answer: {(done.stderr or done.stdout).strip()[:200]}")
    answer = json.loads(done.stdout)
    if answer.get("is_error"):
        raise RuntimeError(str(answer.get("result"))[:200])
    return {"text": answer.get("result", ""), "tokens": answer["usage"]["output_tokens"], "model": ",".join(sorted(answer.get("modelUsage", {})))}


def real_model(alias: str) -> str:
    """The model that an alias such as ``haiku`` means today. One short call, because an alias moves with an update."""
    with tempfile.TemporaryDirectory() as folder:
        return ask_claude("Answer in one word.", "Reply OK.", alias, "low", (), Path(folder))["model"]


def one_run(agent: Agent, task: Task, level: str, print_: str, round_: str, ask=ask_claude) -> Run:
    """Let the agent answer one test at one level, in its own copy of the files."""
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        shutil.copytree(task.folder, work)
        answer = ask(agent.prompt, task.ask, agent.model, level, agent.tools, work)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return Run(now, agent.name, task.name, print_, round_, level, answer["model"], task.missed(agent.name, answer["text"]), answer["tokens"])


# ── The decision ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Decision:
    """What one agent's runs say. ``level`` is the level it should have."""

    level: str
    why: str
    again: bool = False     # a lower level passed once, so test it again next time
    repair: tuple = ()      # checks that no level fixes
    too_easy: bool = False  # nothing was missed at any level, so the test proves nothing


def steady(runs: list[Run]) -> set:
    """The checks that most of these runs missed. One miss alone can be chance."""
    counts = Counter(check for run in runs for check in run.missed)
    return {check for check, times in counts.items() if times * 2 > len(runs)}


def neighbours(level: str) -> tuple[str, str]:
    """The level below and the level above, or "" where there is none."""
    at = STEPS.index(level)
    return (STEPS[at - 1] if at else ""), (STEPS[at + 1] if at + 1 < len(STEPS) else "")


def _total(runs: list[Run]) -> int:
    return sum(len(run.missed) for run in runs)


def decide(level: str, rounds: list[dict], checks: int) -> Decision:
    """Choose a level from the rounds on one fingerprint, oldest first. A round maps a level to its runs."""
    below, above = neighbours(level)
    last = rounds[-1]
    here = steady(last[level])
    fixed = here - steady(last[above]) if above in last else set()
    score = ", ".join(f"{step} missed {_total(last[step])} of {checks * len(last[step])}" for step in STEPS if step in last)
    if fixed:
        return Decision(above, f"{above} finds what {level} keeps missing: {', '.join(sorted(fixed))} ({score})", repair=tuple(sorted(here - fixed)))
    if not any(run.missed for each in rounds for runs in each.values() for run in runs):
        return Decision(level, f"the test is too easy to say anything ({score})", too_easy=True)
    passes = [below in each and _total(each[below]) <= _total(each[level]) for each in rounds[-2:]] if below else []
    if len(passes) == 2 and all(passes):
        return Decision(below, f"{below} did as well as {level} in two rounds ({score})", repair=tuple(sorted(here)))
    return Decision(level, f"{level} stays ({score})", again=bool(passes) and passes[-1], repair=tuple(sorted(here)))


# ── The log, the limit and the stop switch ───────────────────────────────────

class Log:
    """The runs so far, one JSON line each, on this machine only."""

    def __init__(self, folder: Path):
        self.folder, self.file, self.stop = folder, folder / "runs.jsonl", folder / "STOP"

    def runs(self) -> list[Run]:
        lines = self.file.read_text(encoding="utf-8").splitlines() if self.file.exists() else []
        return [Run(**json.loads(line)) for line in lines if line.strip()]

    def add(self, run: Run) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        locked_append(self.file, json.dumps(asdict(run)), timeout=10)

    def rounds(self, print_: str) -> list[dict]:
        """The complete rounds on one fingerprint, oldest first. A round that was cut off does not count."""
        found: dict = {}
        for run in self.runs():
            if run.fingerprint == print_:
                found.setdefault(run.round, {}).setdefault(run.level, []).append(run)
        return [each for _, each in sorted(found.items()) if all(len(runs) == RUNS for runs in each.values()) and len(each) > 1]

    def spent(self, now: datetime.datetime) -> int:
        """Output tokens of the last seven days."""
        since = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return sum(run.tokens for run in self.runs() if run.at >= since)


class Halt(Exception):
    """The round ends here, and the text says why."""


def one_round(agent: Agent, task: Task, print_: str, log: Log, limit: int, ask=ask_claude) -> None:
    """Run one agent three times at its level and at both neighbours, and log each run. The brakes are checked before every call."""
    round_ = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    levels = [step for step in (*neighbours(agent.level), agent.level) if step]

    def one(level: str) -> None:
        if log.stop.exists():
            raise Halt("stopped by the stop switch")
        if log.spent(datetime.datetime.now(datetime.timezone.utc)) >= limit:
            raise Halt(f"the weekly limit of {limit:,} output tokens is reached")
        log.add(one_run(agent, task, level, print_, round_, ask))

    with ThreadPoolExecutor(len(levels)) as pool:
        for _ in range(RUNS):  # three waves, so that a brake stops the round after at most one wave
            list(pool.map(one, levels))


# ── The pull request ─────────────────────────────────────────────────────────

def with_level(text: str, level: str, reason: str) -> str:
    """The agent's file with a new level and its reason, and nothing else changed."""
    for name, value in (("effort", level), ("effort_reason", json.dumps(reason))):
        text, hits = re.subn(rf"^{name}:.*$", lambda _: f"{name}: {value}", text, count=1, flags=re.M)
        if hits != 1:
            raise ValueError(f"the file has no {name} line")
    return text


def github(path: str, method: str = "GET", body: dict | None = None):
    """One call to this repository on GitHub. Works on GitHub itself, so that no checkout is touched."""
    argv = ["gh", "api", f"repos/{REPO}/{path}", "-X", method, *(["--input", "-"] if body else [])]
    done = subprocess.run(argv, input=json.dumps(body) if body else None, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[:300])
    return json.loads(done.stdout)


@dataclass
class Proposal:
    """What one round wants to change: levels in agent files, and new tests."""

    levels: list = field(default_factory=list)   # (Agent, Decision)
    tests: list = field(default_factory=list)    # (folder name, the new test)

    def files(self, today: str, read) -> dict[str, str]:
        """Each changed file on GitHub with its new text. ``read`` gives the text that main has now."""
        new = {}
        for agent, decision in self.levels:
            path = f"agents/{agent.path.name}"
            new[path] = with_level(read(path), decision.level, f"Tested on {today}: {decision.why}.")
        for name, test in self.tests:
            base = f"config/agent-level-tests/{name}"
            new |= {f"{base}/files/{file}": text for file, text in test["files"].items()}
            new[f"{base}/task.json"] = json.dumps({key: value for key, value in test.items() if key != "files"}, indent=1) + "\n"
        return new

    def body(self) -> str:
        lines = [f"- `{agent.name}`: from `{agent.level}` to `{decision.level}`, because {decision.why}." for agent, decision in self.levels]
        lines += [f"- A harder test, `{name}`, for {', '.join(test['agents'])}. {test['written_by']} wrote it, and it was confirmed by {test['confirmed_by']}." for name, test in self.tests]
        return ("## What this does (plain English)\n\nGRIP tests how hard its agents need to think. This round says that these should change:\n\n" + "\n".join(lines)
                + f"\n\nEach agent answered a test with planted faults, {RUNS} times at each level. The agent never sees the answer key. The rule and the brakes are in "
                "`docs/agent-effort-levels.md`.\n\nTo undo a change, revert this pull request. To stop the loop, run `bin/grip-agent-level-loop stop`.\n\n"
                "Written by GRIP's level loop, which V>> allowed to change levels both ways on 2026-12-14.\n")


def open_pull_request(proposal: Proposal, today: str, api=github) -> str:
    """One pull request for the whole round. An older one that is still open waits for its review first."""
    waiting = [pull["html_url"] for pull in api("pulls?state=open&per_page=100") if pull["head"]["ref"].startswith(BRANCH)]
    if waiting:
        return f"{waiting[0]} is still open, so nothing new was proposed"
    branch = f"{BRANCH}{today}"
    api("git/refs", "POST", {"ref": f"refs/heads/{branch}", "sha": api("git/ref/heads/main")["object"]["sha"]})

    def read(path: str) -> str:
        return base64.b64decode(api(f"contents/{path}?ref={branch}")["content"]).decode()

    for path, text in proposal.files(today, read).items():
        old = {"sha": api(f"contents/{path}?ref={branch}")["sha"]} if path.startswith("agents/") else {}
        api(f"contents/{path}", "PUT", {"message": f"chore(agents): {path} from the level test of {today}", "branch": branch, "content": base64.b64encode(text.encode()).decode(), **old})
    return api("pulls", "POST", {"title": f"chore(agents): effort levels from the test of {today}", "head": branch, "base": "main", "body": proposal.body()})["html_url"]


# ── One round over every agent ───────────────────────────────────────────────

class Round:
    """One pass over every agent that has a test. Collects the notes for the operator and the changes to propose."""

    def __init__(self, log: Log, limit: int = WEEKLY_TOKENS, ask=ask_claude, model_of=None, harder=harder_test, agents: Path = ROOT / "agents"):
        self.log, self.limit, self.ask, self.harder, self.agents = log, limit, ask, harder, agents
        self.model_of = model_of or real_model
        self.models: dict = {}
        self.notes: list[str] = []
        self.proposal = Proposal()

    def _rounds(self, agent: Agent, print_: str) -> list[dict]:
        return [each for each in self.log.rounds(print_) if agent.level in each]

    def due(self, agent: Agent, task: Task) -> str:
        """The fingerprint when this agent must be tested now, or "" when nothing changed since its last test."""
        if agent.model not in self.models:
            self.models[agent.model] = self.model_of(agent.model)
        print_ = fingerprint(agent, task, self.models[agent.model])
        rounds = self._rounds(agent, print_)
        if not rounds:
            return print_
        last = decide(agent.level, rounds, len(task.wanted(agent.name)))
        return print_ if last.again or last.level != agent.level else ""

    def examine(self, agent: Agent, task: Task) -> None:
        """Test one agent when it is due, and note what follows from it."""
        print_ = self.due(agent, task)
        if not print_:
            return
        one_round(agent, task, print_, self.log, self.limit, self.ask)
        decision = decide(agent.level, self._rounds(agent, print_), len(task.wanted(agent.name)))
        self.notes.append(f"{agent.name}: {decision.why}" + (f". No level finds {', '.join(decision.repair)}, so check its instructions and the answer key" if decision.repair else ""))
        if decision.level != agent.level:
            self.proposal.levels.append((agent, decision))
        if decision.too_easy and not self.proposal.tests:  # one new test a round is enough to review
            name = f"{task.name}-harder-{datetime.date.today():%Y%m%d}"
            self.proposal.tests.append((name, self.harder(task)))

    def over(self, tasks: list[Task], only: str = "") -> None:
        """Every agent of every test, until a brake ends the round. One agent's failure does not stop the others."""
        for task, name in [(task, name) for task in tasks for name in task.agents if only in ("", name)]:
            try:
                agent = load_agent(name, self.agents)
                if agent.level in STEPS:  # an agent at max has its own reason and end date
                    self.examine(agent, task)
            except Halt as stop:
                self.notes.append(str(stop))
                return
            except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
                self.notes.append(f"{name} on {task.name} was not finished: {type(error).__name__}: {str(error)[:160]}")


def run(log: Log, only: str = "") -> str:
    """One round, and one line that says what it did."""
    if log.stop.exists():
        return "The level loop is stopped. To start it: bin/grip-agent-level-loop start"
    this = Round(log)
    this.over(load_tasks(), only)
    this.notes += ended(read_levels(this.agents), datetime.date.today())
    if this.proposal.levels or this.proposal.tests:
        this.notes.append("pull request: " + open_pull_request(this.proposal, datetime.date.today().isoformat()))
    return "Agent levels: " + ("; ".join(this.notes) or "nothing changed, so nothing was tested")


def tell(line: str) -> None:
    """Print the line, and send it to the operator's own channel when one is set up."""
    print(line)
    subprocess.run([sys.executable, str(ROOT / "lib" / "grip_notify.py"), *notice(line)], capture_output=True, timeout=120, check=False)


def notice(line: str) -> list[str]:
    """The arguments that send this line through GRIP's own notifier."""
    return ["send", "--title", "Agent levels", "--body", line]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grip-agent-level-loop", description="Let each agent's effort level follow what a test shows")
    parser.add_argument("command", choices=("run", "status", "stop", "start"))
    parser.add_argument("--agent", default="", help="only this agent")
    parser.add_argument("--tell", action="store_true", help="send the result to the operator's own channel, as the weekly job does")
    args = parser.parse_args(argv)
    log = Log(get_claude_dir() / "state" / "agent-levels")
    if args.command == "run":
        (tell if args.tell else print)(run(log, args.agent))
        return 0
    if args.command == "stop":
        log.folder.mkdir(parents=True, exist_ok=True)
        log.stop.touch()
    if args.command == "start":
        log.stop.unlink(missing_ok=True)
    spent = log.spent(datetime.datetime.now(datetime.timezone.utc))
    print(f"The level loop is {'stopped' if log.stop.exists() else 'on'}. It used {spent:,} of {WEEKLY_TOKENS:,} output tokens in the last seven days.")
    return 0


if __name__ == "__main__":
    from pq_reexec import reexec_if_incapable as _reexec
    _reexec(Path(__file__))  # an outside council call can write a signed record, so start where it can be signed
    sys.exit(main())
