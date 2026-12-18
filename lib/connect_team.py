"""lib/connect_team.py -- /connect v2's run: code each module of a team plan, then check,
review and commit it.

V>> decided on 2026-12-13 that /connect v2 splits a task by module under one contract that
/meeting-minds writes (lib/connect_plan.py), and that each module goes to its own text-only
coder (lib/connect_coders.py). ``grip-connect run --team`` joins them inside the conductor
(lib/connect.py), which calls :func:`attempts` after the sealed team-plan step:

1. The planner's contract tests are written first, through the coders' safe writer, after
   the same checks a coder's files get.
2. Every module is coded at the same time, one coder seat each and never the planning
   seat, each prompt through the run's redaction shield. A module whose coder fails down
   its whole ladder ends the run.
3. The conductor checks every returned file again before it writes anything: it never
   trusts the coder seam to have checked.
4. The v1 check runs unchanged on the whole change: only planned files changed, no
   credential, no binary, and the tests fail on the base and pass on a clean checkout of
   the head.
5. One reviewer reads the whole diff. Its company wrote no module, did not write the plan
   and did not judge the meeting.
6. A failed check or a blocking concern sends its feedback to the coders for one repair
   round: the check's faults and test output to every coder, and a reviewer's concern only
   to the coder whose file it names. A pass is committed on connect/<RUN_ID> with a
   Coded-By trailer for each module.

Every metered call of a team run, the meeting's, the coders' and the reviewer's, reserves its
worst case before it is sent, against the team-run cap (lib/connect_meter.py, V>> 2026-12-14).
Every code step's record lists what it reserved.
"""

from __future__ import annotations

import functools
import sys
import textwrap
import threading
from itertools import chain
from pathlib import Path, PurePosixPath

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import connect as cn  # noqa: E402
from lib import connect_check as chk  # noqa: E402
from lib import connect_coders as cc  # noqa: E402
from lib import ultrathink_trio as trio  # noqa: E402

#: The most of the last round's failure a coder reads, as the pack and the files are bounded.
FEEDBACK_LIMIT = 8_000
CODED_KEYS = ("module", "seat", "model", "vendor")


def _is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.startswith("test_") and name.endswith(".py")


def view(plan: dict) -> dict:
    """The team plan as the v1 check reads it: every file the change may touch, and its tests
    (the contract tests and every test file a module owns)."""
    contract = {cn._clean_path(test["path"]) for test in plan["contract_tests"]}
    owned = {cn._clean_path(path) for path in chain.from_iterable(m["files"] for m in plan["modules"])}
    files = owned | contract
    return {**plan, "files_allowed": sorted(files),
            "test_paths": sorted(contract | {path for path in owned if _is_test_file(path)})}


def _hashes(files: dict) -> dict:
    return {path: cn.sha256_text(content) for path, content in sorted(files.items())}


def _write(r: cn.Run, files: dict) -> None:
    try:
        cc.write_files(r.wt, files)
    except cc.UnsafeWrite as exc:
        raise cn.Halt("FAIL", f"a file could not be written safely: {exc}") from exc


def _write_contract_tests(r: cn.Run, plan: dict) -> None:
    """Write the planner's contract tests, after the checks a coder's files get."""
    files = {cn._clean_path(test["path"]): test["code"] for test in plan["contract_tests"]}
    owner = {"id": "contract-tests", "files": sorted(files)}
    rules = {"forbidden": r.forbidden, "encrypted": set(chk.git_crypt_paths(r.wt, sorted(files)))}
    problems = cc.preflight(owner, r.wt, **rules) or cc.check_files(files, owner, r.wt, **rules)
    cn._record(r, "contract-tests", {"files": _hashes(files), "problems": problems})
    if problems:
        raise cn.Halt("REFUSED", "the contract tests cannot be written: " + "; ".join(problems))
    _write(r, files)


def _code_modules(code, plan: dict, jobs: list, worktree, rules: dict) -> list:
    """Code every module at once, on daemon threads, so a stop that abandons the coders never
    holds the process open. Returns (module, box) in plan order: a box holds "value" or
    "error"."""
    boxes = [{} for _ in jobs]
    threads = [threading.Thread(target=cn._into, daemon=True, args=(
        box, functools.partial(code, seat=seat, feedback=feedback, **rules), plan, module, worktree))
        for box, (module, seat, feedback) in zip(boxes, jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [(module, box) for box, (module, _seat, _feedback) in zip(boxes, jobs)]


def _entry(module: dict, box: dict) -> dict:
    """One module's line in the code step's record: hashes, ids and model names, no code."""
    error = box.get("error")
    if error is not None:
        return {"module": module["id"], "error": f"{type(error).__name__}: {error}"[:500],
                "attempts": getattr(error, "attempts", [])}
    result = box["value"]
    return {**{key: result.get(key) for key in (*CODED_KEYS, "rung", "attempts")},
            "files": _hashes(result.get("files") or {})}


def _module_problems(r: cn.Run, module: dict, box: dict, encrypted: set) -> list:
    """Why a module's work cannot be written: no result, or files that fail the checks again
    here."""
    if "error" in box:
        return [f"module {module['id']}: {box['error']}"[:500]]
    found = cc.check_files(box["value"].get("files") or {}, module, r.wt, forbidden=r.forbidden,
                           encrypted=encrypted)
    return [f"module {module['id']}: {problem}" for problem in found]


def _module_feedback(check, review, module: dict) -> str:
    """What a module's coder reads of the last round: the check's faults and test output,
    and only the reviewer's concerns about its own files, at most FEEDBACK_LIMIT characters."""
    if check is None:
        return ""
    own = {cn._clean_path(path) for path in module["files"]}
    mine = {"blocking": [concern for concern in (review or {}).get("blocking", [])
                         if cn._clean_path(concern["file"]) in own]}
    return cn._feedback(check, mine)[:FEEDBACK_LIMIT]


def _code(r: cn.Run, plan: dict, coders: dict, last: tuple, attempt: int) -> list:
    """Code every module, seal what came back, check it again and write it. ``last`` is
    the previous round's (check, review), or (None, None). Returns each module's coder:
    module id, seat, model and vendor. A stop or a veto ends every coder at its next call,
    and the run as STOPPED, never FAIL (GRIP#10685)."""
    from lib import connect_meter

    cn._checkpoint(r)
    meter = connect_meter.Meter(r.budget, stop_reason=functools.partial(cn._stop_why, r))
    rules = {"forbidden": r.forbidden, "shield": r.deps.shield,
             "transports": meter.transports(r.deps.transports),
             "encrypted": set(chk.git_crypt_paths(r.wt, view(plan)["files_allowed"]))}
    jobs = [(module, coders[module["id"]], _module_feedback(*last, module)) for module in plan["modules"]]
    work = functools.partial(_code_modules, r.deps.team_code or cc.code_module, plan, jobs, r.wt, rules)
    outcomes = cn._braked(r, "the coding round", work)
    problems = list(chain.from_iterable(_module_problems(r, module, box, rules["encrypted"])
                                        for module, box in outcomes))
    cn._record(r, f"code-{attempt}", {"modules": [_entry(module, box) for module, box in outcomes],
                                       "problems": problems,
                                       "feedback_sha256": [cn.sha256_text(job[2]) for job in jobs],
                                       "reserved": meter.ledger(), "reserved_micro": meter.total()})
    cn._checkpoint(r)  # a stop that reached the coders ends the run STOPPED, not FAIL
    if problems:
        raise cn.Halt("FAIL", "; ".join(problems)[:2000])
    _write(r, dict(chain.from_iterable(box["value"]["files"].items() for _module, box in outcomes)))
    return [{key: box["value"].get(key) for key in CODED_KEYS} for _module, box in outcomes]


def _planning_vendors(r: cn.Run) -> set:
    """The companies that wrote the plan and judged the meeting. A planner seam that names
    no planning company falls back to the planning seat's first rung."""
    ladder = trio.LADDER.get(r.team.get("seat") or "", ())
    planner = r.team.get("planner_vendor") or (ladder[0].vendor if ladder else "")
    return {vendor for vendor in (planner, r.team.get("judge_vendor")) if vendor}


def _review(r: cn.Run, plan_view: dict, check: dict, attempt: int, coded: list) -> dict:
    """The v1 review, by a reviewer whose company wrote no module, did not write the plan
    and did not judge the meeting."""
    excluded = {entry["vendor"] for entry in coded} | _planning_vendors(r)
    out = {seat.id for seat in r.deps.roles.seats["reviewer"] if seat.vendor in excluded}
    if out - r.unavailable:
        r.notes.append(f"reviewers from {', '.join(sorted(excluded))} are out: their company "
                       "coded a module, wrote the plan or judged the meeting")
        r.unavailable |= out
    if r.roster["reviewer"].id in r.unavailable:
        cn._reassign(r)
    return cn._review(r, plan_view, check, attempt)


def commit_message(r: cn.Run, plan: dict, coded: list) -> str:
    """The commit's message: the meeting that planned, each module's coder, the reviewer."""
    seat = r.roster["reviewer"]
    meeting = str(r.team.get("meeting_sha256") or "")[:12]
    return "\n".join([
        f"connect: {textwrap.shorten(plan['goal'], width=64, placeholder='...')}", "",
        f"Task: {' '.join(r.req.task.split())[:400]}", "",
        f"Planned-By: /meeting-minds, the {r.team.get('seat')} seat's plan, judged by "
        f"{r.team.get('judge')} (meeting {meeting})",
        *[f"Coded-By: {entry['module']}, {entry['model']} ({entry['vendor']})" for entry in coded],
        f"Reviewed-By: {r.served.get('reviewer', seat.model)} ({seat.vendor}, {seat.billing})",
        f"Connect-Run: {r.id}", f"Connect-Last-Leaf: {r.leaves[-1]['id']}", ""])


def attempts(r: cn.Run, plan: dict) -> dict:
    """Write the contract tests, then code, check and review, with one repair round after a
    failed check or a blocking concern. The conductor commits a pass."""
    plan_view = view(plan)
    _write_contract_tests(r, plan)
    coders = cc.assign_coders(plan["modules"], planner=r.team.get("seat") or "")
    last, rounds = (None, None), 1 + r.deps.roles.repair_rounds
    for attempt in range(rounds):
        coded = _code(r, plan, coders, last, attempt)
        check = cn._check(r, plan_view, attempt)
        review = _review(r, plan_view, check, attempt, coded) if check["ok"] else None
        if review is not None and not review["blocking"]:
            cn._checkpoint(r)  # a stop or veto that arrived during the review still wins
            return {"outcome": "PASS", "attempts": attempt + 1, "coded": coded,
                    "message": commit_message(r, plan, coded)}
        last = (check, review)
    return {"outcome": "FAIL", "attempts": rounds,
            "why": "the change still failed its check or review after the repair round"}
