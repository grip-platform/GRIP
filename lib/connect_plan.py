"""lib/connect_plan.py -- /connect v2's team plan: one change, split by module under one contract.

V>> 2026-12-13, in one /hitl round: /connect v2 splits a task BY MODULE under one shared
contract that /meeting-minds writes. Each module goes to one text-only coder, Fable 5.2
among them, and each module gets its own deterministic check and a review from another
vendor.

This is the planning slice: the question the minds answer, the plan's shape, the checks
a plan must pass with no model, and the choice of plan from a meeting. The conductor
(lib/connect.py) builds the context pack and runs the coders.

THE PLAN, one JSON object in a ```json fence:
  goal            one line
  contract        {"interfaces": [{"name", "provider", "signature", "behaviour"}],
                   "error_semantics": "how a failure crosses a module boundary"}
  modules         [{"id", "purpose", "files": [...], "provides": [...], "consumes": [...]}]
  contract_tests  [{"path": "tests/test_*.py", "code": "..."}], written by the planner and
                  never by a module's coder, so the check comes from a different team
  risks           [...]

``error_semantics`` is required. The live meeting of 2026-12-13 (council seal
48c17b52c3c2856b) named cross-module failure semantics as the field a plan most often
leaves out. A coder sees only its module and the contract, so every interface needs its
``behaviour`` and every module its ``purpose`` too.

This module imports lib/connect.py. The conductor must therefore import this module
inside a function, never at module scope, or the two would import each other.
"""
from __future__ import annotations

import ast
import posixpath
import re
import sys
from collections import Counter
from itertools import chain
from pathlib import Path
from typing import Callable, Optional

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import connect  # noqa: E402
from lib import meeting_minds as mm  # noqa: E402

MAX_MODULES = 5
_TEST_NAME = re.compile(r"test_[^/]*\.py")

TEAM_PLAN_CONTRACT = """You are one mind of /meeting-minds, planning one change for /connect v2. You
cannot run tools. The change is split into modules. Each module goes to one coder from a
different company, who sees only that module, the shared contract and the contract tests,
and returns file contents.

Put your plan in ONE ```json fenced block with exactly these fields:
{"goal": "one line",
 "contract": {"interfaces": [{"name": "...", "provider": "<module id>", "signature": "exact signature",
                              "behaviour": "inputs, outputs and side effects"}],
              "error_semantics": "how a failure crosses a module boundary: what is raised or returned"},
 "modules": [{"id": "m1", "purpose": "...", "files": ["path"], "provides": ["interface name"],
              "consumes": ["interface name"]}],
 "contract_tests": [{"path": "tests/test_name.py", "code": "complete pytest file"}],
 "risks": ["..."]}

Rules:
- 1 to {max_modules} modules. No file belongs to two modules. Every path sits under one of: {roots}.
- Every interface names the module that provides it, and that module lists it in provides.
  A module consumes only interfaces the contract names.
- contract_tests are complete pytest files named test_*.py that you write now. They fail on the
  current code and pass once every module is done, and no module's files include them.
- error_semantics is required.
- Never name hooks, CI workflows, settings, rules, agent instructions or encrypted files.
- When the task cannot be split safely, plan one module.
- Bracketed placeholders such as [PERSON-1] are redaction marks added before you saw the text.
Outside the JSON block, give your reasoning briefly and the observation that would prove your
plan wrong.

TASK:
{task}

CONTEXT:
{pack}
"""


class PlanRefused(RuntimeError):
    """No mind of the meeting returned a plan that passed the checks."""

    def __init__(self, message: str, rejected: dict) -> None:
        super().__init__(message)
        self.rejected = dict(rejected)


def team_plan_prompt(task: str, pack: str, roots=connect.DEFAULT_ROOTS,
                     max_modules: int = MAX_MODULES) -> str:
    """The question the minds answer. Slots are filled in one pass, so braces inside the
    task or the pack are never filled again."""
    return connect._fill(TEAM_PLAN_CONTRACT, task=task, pack=pack, roots=", ".join(roots),
                         max_modules=str(max_modules))


# --- the shape ------------------------------------------------------------------------------


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _names(value) -> bool:
    return isinstance(value, list) and all(map(_text, value))


def _record_ok(item, keys: tuple) -> bool:
    return isinstance(item, dict) and all(_text(item.get(key)) for key in keys)


def _records(value, keys: tuple) -> bool:
    """A non-empty list of objects, each with a non-empty string under every key."""
    return isinstance(value, list) and bool(value) and all(_record_ok(item, keys) for item in value)


def _module_ok(module: dict) -> bool:
    return (_names(module.get("files")) and bool(module["files"])
            and _names(module.get("provides", [])) and _names(module.get("consumes", [])))


def _module_shape(modules) -> list:
    if not _records(modules, ("id", "purpose")):
        return ["modules must be a non-empty list of objects, each with an id and a purpose"]
    return [f"module {m['id']}: files must be a non-empty list of paths, and provides and "
            "consumes lists of names" for m in modules if not _module_ok(m)]


def _shape(raw) -> list:
    """What the plan lacks before any of its meaning can be checked."""
    if not isinstance(raw, dict):
        return ["the reply holds no JSON plan"]
    contract = raw.get("contract") if isinstance(raw.get("contract"), dict) else {}
    problems = ["goal is empty"] if not _text(raw.get("goal")) else []
    problems += [] if _text(contract.get("error_semantics")) else [
        "contract.error_semantics is empty: say how a failure crosses a module boundary"]
    problems += [] if _records(contract.get("interfaces"), ("name", "provider", "signature", "behaviour")) else [
        "contract.interfaces must be a non-empty list of objects with name, provider, signature "
        "and behaviour"]
    problems += [] if _records(raw.get("contract_tests"), ("path", "code")) else [
        "contract_tests must be a non-empty list of objects with path and code"]
    return problems + _module_shape(raw.get("modules"))


# --- the meaning ----------------------------------------------------------------------------


def _file_pairs(module: dict) -> list:
    return [(connect._clean_path(path), module["id"]) for path in module["files"]]


def _ownership_problems(modules: list, max_modules: int) -> list:
    """At most ``max_modules`` modules, unique ids, and one owner for every file."""
    problems = [f"more than {max_modules} modules"] if len(modules) > max_modules else []
    ids = Counter(m["id"] for m in modules)
    problems += [f"two modules share the id {i}" for i in sorted(i for i, n in ids.items() if n > 1)]
    owners: dict = {}
    for path, module_id in chain.from_iterable(map(_file_pairs, modules)):
        owners.setdefault(path, []).append(module_id)
    return problems + [f"{path} belongs to modules {', '.join(mods)}: a file has one owner"
                       for path, mods in sorted(owners.items()) if path and len(mods) > 1]


def _unknown_names(module: dict, known: set) -> list:
    used = set(module.get("provides", [])) | set(module.get("consumes", []))
    return [f"module {module['id']} uses {name}, which the contract does not name"
            for name in sorted(used - known)]


def _interface_problems(contract: dict, modules: list) -> list:
    """Every interface has one providing module that lists it, and modules use only
    interfaces the contract names."""
    provides = {m["id"]: set(m.get("provides", [])) for m in modules}
    names = Counter(i["name"] for i in contract["interfaces"])
    problems = [f"the contract names the interface {n} twice" for n in sorted(n for n, c in names.items() if c > 1)]
    problems += [f"interface {i['name']}: provider {i['provider']} is not a module that lists it in provides"
                 for i in contract["interfaces"] if i["name"] not in provides.get(i["provider"], set())]
    unknown = [_unknown_names(m, set(names)) for m in modules]
    return problems + list(chain.from_iterable(unknown))


def _is_test_function(node) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")


def _contract_test_problem(test: dict, module_files: set) -> list:
    path = connect._clean_path(test["path"])
    problems = [] if _TEST_NAME.fullmatch(posixpath.basename(path)) else [
        f"contract test {test['path']} is not a pytest file named test_*.py"]
    if path in module_files:
        problems.append(f"contract test {path} belongs to a module: the planner writes it, never a coder")
    try:
        tree = ast.parse(test["code"])
    except (SyntaxError, ValueError) as exc:  # Python 3.11 raised ValueError on a null byte
        return problems + [f"contract test {path} is not valid Python: {exc}"]
    if not any(map(_is_test_function, ast.walk(tree))):
        problems.append(f"contract test {path} defines no test function, so it checks nothing")
    return problems


def _risks(value) -> list:
    """The plan's risks as a list of strings: one string stays one risk."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in value] if isinstance(value, list) else []


def validate_team_plan(raw, *, roots=connect.DEFAULT_ROOTS, forbidden: Callable = lambda path: False,
                       encrypted=frozenset(), hidden=frozenset(),
                       max_modules: int = MAX_MODULES) -> tuple:
    """(plan, problems), with no model: shape, ownership, interfaces, contract tests, scope.

    ``forbidden``, ``encrypted`` and ``hidden`` are the conductor's own path rules
    (connect_check.forbidden_matcher, git-crypt paths, --hide), applied through
    connect._scope exactly as /connect v1 applies them to a one-coder plan.
    """
    problems = _shape(raw)
    if problems:
        return {}, problems
    modules, tests = raw["modules"], raw["contract_tests"]
    module_paths = list(chain.from_iterable(m["files"] for m in modules))
    paths = module_paths + [t["path"] for t in tests]
    module_files = set(map(connect._clean_path, module_paths))
    _kept, scope = connect._scope(paths, roots, forbidden, set(encrypted), set(hidden))
    problems = (_ownership_problems(modules, max_modules) + _interface_problems(raw["contract"], modules)
                + list(chain.from_iterable(_contract_test_problem(t, module_files) for t in tests)) + scope)
    distinct = set(map(connect._clean_path, paths))
    problems += [f"more than {connect.MAX_FILES} files"] if len(distinct) > connect.MAX_FILES else []
    plan = {key: raw[key] for key in ("goal", "contract", "modules", "contract_tests")}
    plan["risks"] = _risks(raw.get("risks"))
    return plan, problems


# --- choosing the plan from a meeting --------------------------------------------------------




def _pick_order(result) -> list:
    """The judge's pick first when its verdict is usable, then the other minds in seat order."""
    seats = list(result.positions)
    best = str(result.verdict.get("best", "")).lower() if result.verdict.get("usable") else ""
    # Every seat's model name holds its seat id (claude-fable-5-2, gemini-4-carbon), so
    # a pick that names the model names the seat too.
    picked = [seat for seat in seats if best and seat in best]
    return picked + [seat for seat in seats if seat not in picked]


def choose_plan(result, validate: Callable) -> tuple:
    """(seat, plan, rejected): the first mind, the judge's pick first, whose position holds a
    plan that passes ``validate``. ``rejected`` names every mind tried before it, and why."""
    rejected: dict = {}
    for seat in _pick_order(result):
        plan, problems = validate(connect.parse_json(result.positions[seat]))
        if not problems:
            return seat, plan, rejected
        rejected[seat] = problems
    return None, {}, rejected


def plan_team(task: str, pack: str, *, roots=connect.DEFAULT_ROOTS,
              forbidden: Callable = lambda path: False, encrypted=frozenset(), hidden=frozenset(),
              max_modules: int = MAX_MODULES, rounds: int = 2, ground_mode: str = "off",
              convene: Optional[Callable] = None, transports=None,
              consult: Optional[Callable] = None, judge_fn: Optional[Callable] = None) -> dict:
    """Hold a meeting on the task and return the plan that passed, with its provenance.

    The other minds' round-2 tests of the chosen plan come back as ``tests_of_plan``, so
    the coders and the reviewers can read what the meeting already found wrong with it;
    it is ``{}`` when round 2 did not run.
    Grounding is off by default: a /connect task is about the repository in the pack, not
    about GRIP's own records. ``ground_mode`` takes /meeting-minds' modes: auto, on
    and off. ``transports``, ``consult`` and ``judge_fn`` reach the meeting, so the
    /connect conductor can reserve every metered call's worst case before it is sent. Raises :class:`PlanRefused` when no mind's plan passes.
    """
    prompt = team_plan_prompt(task, pack, roots, max_modules)
    result = (convene or mm.convene)(prompt, rounds=rounds, ground_mode=ground_mode, transports=transports,
                                     consult=consult, judge_fn=judge_fn)

    def validate(raw):
        return validate_team_plan(raw, roots=roots, forbidden=forbidden, encrypted=encrypted,
                                  hidden=hidden, max_modules=max_modules)

    seat, plan, rejected = choose_plan(result, validate)
    if seat is None:
        raise PlanRefused("no mind's plan passed the checks: " + "; ".join(
            f"{s}: {', '.join(p)}" for s, p in rejected.items()), rejected)
    tests = {other: found[seat] for other, found in result.falsifications.items() if seat in found}
    return {"seat": seat, "plan": plan, "rejected": rejected, "tests_of_plan": tests,
            "judge": result.judge, "verdict_best": result.verdict.get("best", ""),
            "meeting_sha256": result.sha256, "debate_record": result.trio_record_path,
            **_planning_companies(result, seat)}


def _planning_companies(result, seat: str) -> dict:
    """The companies that wrote the plan and judged the meeting, so a /connect reviewer can
    come from neither: the serving vendor of the planning seat, and the judge's."""
    minds = getattr(result, "minds", None) or {}
    judge = getattr(result, "judge", "") or ""
    return {"planner_vendor": (minds.get(seat) or {}).get("vendor", ""),
            "judge_vendor": mm.trio.model_vendor(mm.sc.model_of(judge)) if judge in mm.sc.REGISTRY else ""}
