"""Overnight stack-dogfood escalation: ideate a fix, then open a DRAFT PR.

This is the second, sensitive phase of the overnight loop. The check phase
(``loop.run_once``) only reads state and writes reports; this phase can prepare
a fix and open a pull request. Four safety properties are structural, not
conventions:

* **Public-products floor.** A product reaches ``draft-pr`` only through
  ``loop.wave_mode``, which can never return ``draft-pr`` for HAL or GRIP
  (they hold the merge machinery). ``gate_wave_mode`` re-checks it here, so the
  floor is enforced at both the plan step and the push step.
* **Agent holds no credentials.** The fix-preparation agent runs under
  ``agent_env``: every GitHub token is stripped, ``GH_CONFIG_DIR`` points at an
  empty directory, and ``GIT_TERMINAL_PROMPT=0`` — so even though the agent has
  Bash, a ``git push`` or ``gh`` call cannot authenticate. Only the runner,
  with the ambient environment, can push.
* **Runner gates before it pushes.** ``preflight`` runs, in order, the
  wave-mode floor, a configured escalation repo, the public-profile leak sweep
  (what ``redaction_shield verify --strict --profile public`` reports) over the
  changed files, and then the push gate. For a code repo that is the product's
  own tests; for a docs-only repo (``gate_profile: docs``, e.g. the HAPPI spec,
  which has no test suite) it is instead a check that every changed file is
  documentation -- the leak sweep still runs first, unchanged. The first
  failure stops it; a missing repo, a missing test command, a path that cannot
  be read, or a non-doc change in a docs repo fails CLOSED.
* **The leak sweep judges the change, not the file.** Each changed file is
  scanned as committed at the branch head and as it stood where the branch left
  its base, and only the findings the change ADDS block (counted per finding,
  so a second copy of an existing finding is new). Findings already on the base
  were published before this change and are reported apart as ``preexisting``,
  never dropped. A deleted file needs no sweep. A finding is reported by file,
  line, category and digest -- never by the text it matched, which would carry
  the leak into the log. An agent that changed nothing ends the item as
  ``no-change`` ("the agent found no safe fix"), which is not a gate failure.
* **Draft only, never merge.** ``draft_pr_argv`` always passes ``--draft`` and
  there is no merge call anywhere in this module. The human merges.

Dry-run is the default. ``run_wave(..., live=False)`` writes the ideation brief
and reports what it WOULD do; nothing is spawned, swept, or pushed. The live
path is a deliberate operator step (see ``cli`` / the launchd template).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_LIB = Path(__file__).resolve().parent.parent  # lib/
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from claude_dir import get_claude_dir, install_dir  # noqa: E402
from claude_signin import signin_folder  # noqa: E402  -- GRIP#8918/#9388

from .loop import LoopConfig, _iso, _log, wave_mode
from .report import findings_for, read_report

# The fix-preparation agent's capability allowlist. Bash is needed to run the
# product's own ideation/tests, so this lock is defence-in-depth, NOT the push
# guarantee — ``agent_env`` (credential stripping) is what actually stops a
# push. Allowlist, never denylist: a renamed/unknown tool degrades to fewer
# capabilities (untrusted-content-capability-lock.md mandate #3).
AGENT_TOOLS = "Read,Grep,Glob,Bash,Write,Edit"
WAVES_REL = "state/stack-dogfood/waves"
GH_TOKEN_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
_DRY_RUN_SUFFIX = (
    "\n\n[DRY-RUN] Report ONLY the single highest-value safe fix you WOULD "
    "prepare. Change NOTHING: no edits, no commits, no pushes, no PRs."
)
NO_CHANGE_REASON = "the agent found no safe fix"
CHANGES_UNREADABLE = ("the files the agent changed could not be listed, so "
                      "nothing was swept (fail-closed)")
# How many grouped findings a block reason names before it says "and N more".
REASON_FINDINGS_SHOWN = 5


@dataclass(frozen=True)
class WaveItem:
    """One product's place in a wave: its mode and the findings to act on."""

    product: str
    mode: str  # "draft-pr" | "brief"
    findings: tuple[str, ...]


@dataclass(frozen=True)
class Change:
    """One file the prepared branch changed against its base: git's
    name-status letter (``A`` added, ``M`` modified, ``D`` deleted, ``T`` type
    changed) and the path relative to the product clone."""

    status: str
    path: str

    @property
    def deleted(self) -> bool:
        """A deleted file has no text left to publish, so it needs no sweep."""
        return self.status == "D"


@dataclass(frozen=True)
class GateResult:
    """One preflight gate outcome.

    ``preexisting`` is filled by the leak sweep alone: findings that were
    already on the base before the change, grouped as
    ``{path, category, digest, lines}``. They never block and are never
    dropped, so the log shows what the public repo already holds."""

    gate: str
    ok: bool
    reason: str
    preexisting: tuple = ()

    def as_dict(self) -> dict:
        out = {"gate": self.gate, "ok": self.ok, "reason": self.reason}
        if self.preexisting:
            out["preexisting"] = list(self.preexisting)
        return out


@dataclass(frozen=True)
class Runners:
    """Injected side-effect boundaries, so the whole module is testable without
    spawning an agent, sweeping a repo, running tests, or touching GitHub.

    Each returns ``(exit_code, detail)`` with ``0`` meaning success, except
    ``changed_paths``, which returns the prepared branch's changes against
    ``base`` (``[]`` for none, ``None`` when git could not list them), and
    ``leak_sweep``, which adds the grouped pre-existing findings as a third
    element. The defaults are wired in ``default_runners`` and only run in
    ``live`` mode.
    """

    run_agent: object  # (argv, env, cwd) -> (int, str)
    leak_sweep: object  # (changes, cwd, base) -> (int, str, list[dict])
    run_tests: object  # (cmd, cwd) -> (int, str)
    open_pr: object  # (argv, cwd) -> (int, str)
    changed_paths: object  # (cwd, base) -> list[Change] | None
    prepare_branch: object  # (branch, base, cwd) -> (int, str)
    push_branch: object  # (branch, cwd) -> (int, str)


# ---- configuration -------------------------------------------------------

def load_escalation(path) -> dict:
    """The ``escalation`` block of a stack-dogfood config: a per-product map
    ``{product: {repo, test_cmd, workdir}}``. Absent/malformed → ``{}`` (every
    gate then fails closed). The block lives in the same file as ``LoopConfig``;
    ``LoopConfig.from_dict`` ignores it, so the two never collide."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {}
    block = data.get("escalation", {})
    return block if isinstance(block, dict) else {}


def _entry(escalation: dict, product: str) -> dict:
    entry = escalation.get(product)
    return entry if isinstance(entry, dict) else {}


def repo_for(escalation: dict, product: str) -> str | None:
    return _entry(escalation, product).get("repo") or None


def test_cmd_for(escalation: dict, product: str) -> str | None:
    return _entry(escalation, product).get("test_cmd") or None


def workdir_for(escalation: dict, product: str) -> str | None:
    raw = _entry(escalation, product).get("workdir")
    return str(Path(raw).expanduser()) if raw else None


# ---- planning ------------------------------------------------------------

def plan_items(config: LoopConfig, claude_dir=None) -> list[WaveItem]:
    """One ``WaveItem`` per product that has a persisted report WITH findings.
    A product with no report, or a clean report, is skipped (nothing to fix).
    The mode comes from ``wave_mode``, so HAL and GRIP are always ``brief``."""
    claude_dir = claude_dir or get_claude_dir()
    items: list[WaveItem] = []
    for product in config.products:
        report = read_report(claude_dir, product)
        if report is None:
            continue
        findings = findings_for(report)
        if not findings:
            continue
        items.append(
            WaveItem(product, wave_mode(config, product),
                     tuple(f.text for f in findings))
        )
    return items


def ideation_brief(item: WaveItem, pick_file=None) -> str:
    """The operator-authored brief handed to the fix-preparation agent. It is
    deterministic text (no model call here — the agent does the ideation), and
    it forbids the agent from pushing or opening a PR; the runner does that,
    only after the gates pass. With ``pick_file`` it also asks the agent to name
    the idea it chose there; the runner records the round whether it does or
    not (``_record_grip_work``), so the record never depends on this request."""
    lines = [
        f"# Stack-dogfood fix wave: {item.product} ({item.mode})",
        "",
        "## Findings to address",
    ]
    lines += [f"- {text}" for text in item.findings]
    lines += [
        "",
        "## Your task",
        "1. Ideate ranked fixes for the findings above (use /ultraideate).",
        "2. Prepare ONLY the single highest-value, lowest-risk fix, as a commit",
        "   on the CURRENT branch (already created for this wave -- do not create",
        "   or switch branches). Keep it small and reviewable.",
        "3. Do NOT push. Do NOT open a pull request. Do NOT merge anything.",
        "   You have no GitHub credentials; the runner opens a DRAFT PR for",
        "   review only after a leak sweep and the product's own tests pass.",
        "4. If no safe fix is clear, change nothing and say so.",
    ]
    if pick_file is not None:
        lines += [
            f"5. Write the idea you chose to {pick_file} as JSON:",
            '   {"run_id": "<the run id /ultraideate printed>", "picked_ids": ["<idea id>"]}.',
            "   Write nothing there if you chose no idea.",
        ]
    return "\n".join(lines) + "\n"


def brief_path(claude_dir, product: str) -> Path:
    return Path(claude_dir) / WAVES_REL / f"{product}.md"


def pick_path(claude_dir, product: str) -> Path:
    """Where the agent may name the idea it chose: beside the brief, outside the product's clone."""
    return Path(claude_dir) / WAVES_REL / f"{product}.pick.json"


def write_brief(item: WaveItem, claude_dir) -> Path:
    path = brief_path(claude_dir, item.product)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(ideation_brief(item, pick_file=pick_path(claude_dir, item.product)))
    tmp.replace(path)
    return path


# ---- agent spawn (credential-stripped) -----------------------------------

def agent_env(base: dict | None = None, *, gh_config_dir, claude_dir=None,
              origin: str | None = None, wave: str | None = None) -> dict:
    """The fix-preparation agent's environment: every GitHub token removed,
    ``GH_CONFIG_DIR`` repointed at an empty directory, terminal prompts off and
    the capability lock engaged. A ``git push`` or ``gh`` call then cannot
    authenticate, so the agent cannot push even with Bash.

    ``origin`` and ``wave`` reach ``/ultraideate rank`` as
    ``GRIP_ULTRAIDEATE_ORIGIN`` and ``GRIP_ULTRAIDEATE_WAVE``, so every round the
    agent starts is tagged as the night check's and as this run's, and the
    runner can record it afterwards; an inherited value is never passed on.

    Also resolves the operator's Claude sign-in the same way
    ``bin/grip-security-heal`` does (``lib/claude_signin.py``, GRIP#8918/#9388):
    under launchd this agent is a headless ``claude -p`` with no shell profile,
    so without ``CLAUDE_CONFIG_DIR`` it can find another, older sign-in or none.
    A caller that already chose a folder or credential, or an inherited
    environment with a working sign-in, is left exactly as it is; otherwise
    the folder is set only when the GRIP folder itself has a working sign-in.
    """
    env = dict(os.environ if base is None else base)
    for var in GH_TOKEN_VARS + ("GRIP_ULTRAIDEATE_ORIGIN", "GRIP_ULTRAIDEATE_WAVE"):
        env.pop(var, None)
    if origin:
        env["GRIP_ULTRAIDEATE_ORIGIN"] = origin
    if wave:
        env["GRIP_ULTRAIDEATE_WAVE"] = wave
    env["GH_CONFIG_DIR"] = str(gh_config_dir)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GRIP_OVERNIGHT_CAPABILITY_LOCK"] = "on"
    folder, _source = signin_folder(env, claude_dir or get_claude_dir())
    if folder:
        env["CLAUDE_CONFIG_DIR"] = folder
    return env


def agent_argv(prompt_path, *, dry_run: bool, claude_bin: str | None = None) -> list[str]:
    """``claude -p`` for the fix-preparation agent, with an always-on ``--tools``
    lock (not env-gated, unlike the generic overnight wave) and the prompt read
    from ``prompt_path``. ``--dangerously-skip-permissions`` is orthogonal to the
    capability lock: a headless agent has no TTY to answer a prompt, and the
    lock plus ``agent_env`` bound what it can do."""
    prompt = Path(prompt_path).read_text()
    if dry_run:
        prompt += _DRY_RUN_SUFFIX
    exe = claude_bin or os.environ.get("GRIP_OVERNIGHT_CLAUDE_BIN", "claude")
    return [exe, "-p", prompt, "--dangerously-skip-permissions", f"--tools={AGENT_TOOLS}"]


# ---- runner preflight gates ----------------------------------------------

def gate_wave_mode(config: LoopConfig, product: str) -> GateResult:
    mode = wave_mode(config, product)
    return GateResult("wave-mode", mode == "draft-pr", f"mode={mode}")


def gate_repo(escalation: dict, product: str) -> GateResult:
    repo = repo_for(escalation, product)
    return GateResult("repo", repo is not None, repo or "no escalation repo configured")


def gate_leak_sweep(changes, workdir, base, *, runner) -> GateResult:
    """The leak sweep over the change. ``runner`` judges only what the change
    adds and returns the findings already on the base as a third element,
    which travel on the result as ``preexisting``."""
    if not changes:
        return GateResult("leak-sweep", False, "no changed files to sweep")
    code, detail, preexisting = runner(changes, workdir, base)
    return GateResult("leak-sweep", code == 0, detail, tuple(preexisting))


def gate_tests(escalation: dict, product: str, workdir, *, runner) -> GateResult:
    cmd = test_cmd_for(escalation, product)
    if not cmd:
        return GateResult("tests", False, "no test_cmd configured (fail-closed)")
    code, detail = runner(cmd, workdir)
    return GateResult("tests", code == 0, detail)


DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc")
DOC_NAMES = ("LICENSE", "LICENCE", "NOTICE", "AUTHORS", "COPYING")


def profile_for(escalation: dict, product: str) -> str:
    """The gate profile for a product: "code" (run the product's tests) or
    "docs" (a documentation-only repo, e.g. the HAPPI spec, which has no test
    suite). An unknown value falls back to "code", the stricter profile."""
    value = _entry(escalation, product).get("gate_profile", "code")
    return value if value in ("code", "docs") else "code"


def _is_doc(path: str) -> bool:
    return path.lower().endswith(DOC_SUFFIXES) or Path(path).name in DOC_NAMES


def gate_docs(paths) -> GateResult:
    """The test-gate stand-in for a docs-only repo. There is no code to test, so
    the property to enforce is that the change stays documentation: every changed
    file must be a documentation file. This is a NEW safety property (the agent
    cannot slip code into a docs repo), not a bypass -- the leak sweep still runs
    ahead of it, unchanged."""
    if not paths:
        return GateResult("docs", False, "no changed files")
    non_docs = [p for p in paths if not _is_doc(p)]
    if non_docs:
        return GateResult("docs", False, f"non-documentation files changed: {non_docs[:5]}")
    return GateResult("docs", True, f"{len(paths)} documentation file(s) changed")


def preflight(config: LoopConfig, escalation: dict, product: str, changes, workdir,
              *, base: str, leak_runner, test_runner) -> list[GateResult]:
    """Run the gates in order, stopping at the first failure. The order is
    load-bearing: the floor and the repo are cheap and decide eligibility; the
    leak sweep ALWAYS runs; then the push is gated by the product's tests, or,
    for a docs-only repo (``gate_profile: docs``), by the docs-only check.

    ``changes`` are ``Change`` entries relative to the product's clone. The
    sweep reads each file through git inside ``workdir``, at the branch head
    and where the branch left ``base``. The docs check still sees every path,
    deletions included, so a docs repo stays documentation-only."""
    paths = [change.path for change in changes]
    checks = [
        lambda: gate_wave_mode(config, product),
        lambda: gate_repo(escalation, product),
        lambda: gate_leak_sweep(changes, workdir, base, runner=leak_runner),
    ]
    if profile_for(escalation, product) == "docs":
        checks.append(lambda: gate_docs(paths))
    else:
        checks.append(lambda: gate_tests(escalation, product, workdir, runner=test_runner))
    results: list[GateResult] = []
    for check in checks:
        result = check()
        results.append(result)
        if not result.ok:
            break
    return results


# ---- draft-PR argv (pure) ------------------------------------------------

def draft_pr_argv(repo: str, branch: str, title: str, body_file) -> list[str]:
    """``gh pr create`` for a DRAFT PR. ``--body-file`` takes a real path, never
    ``-`` (rtk feeds ``gh pr create`` an empty stdin — rules/bash-safety.md).
    Always ``--draft``; this module has no merge path."""
    return [
        "gh", "pr", "create", "-R", repo, "--draft",
        "--head", branch, "--title", title, "--body-file", str(body_file),
    ]


# ---- execution -----------------------------------------------------------

def _branch_name(product: str, now_epoch: float) -> str:
    stamp = datetime.fromtimestamp(now_epoch, timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"dogfood/{product}-{stamp}"


def _dry_summary(item: WaveItem, escalation: dict, brief: Path) -> dict:
    return {
        "product": item.product,
        "mode": item.mode,
        "action": "dry-run",
        "brief": str(brief),
        "would_open_pr": item.mode == "draft-pr",
        "repo": repo_for(escalation, item.product),
        "findings": list(item.findings),
    }


def base_for(escalation: dict, product: str) -> str:
    """The product repo's base branch for the draft PR (default ``main``)."""
    return _entry(escalation, product).get("base") or "main"


def _blocked(item: WaveItem, stage: str, reason: str, **extra) -> dict:
    return {"product": item.product, "mode": item.mode, "action": "blocked",
            "blocked_on": stage, "reason": reason, **extra}


def _run_live_draft_pr(item: WaveItem, config: LoopConfig, escalation: dict,
                       runners: "Runners", *, claude_dir, gh_config_dir,
                       now_epoch: float) -> dict:
    """Live draft-PR path for ONE public product. The branch lifecycle is the
    load-bearing part (#9252): the runner creates an isolated branch off the
    product repo's base BEFORE the agent runs, the credential-stripped agent
    commits its fix onto that branch, and after the gates pass the RUNNER (which
    holds the credentials) PUSHES the branch — so ``gh pr create --head`` has a
    branch to point at. The agent can never push; the runner always pushes
    before it opens the PR, and only if every gate passed.

    An agent that changed nothing ends the item as ``no-change``, not as a gate
    failure; changes git could not list fail closed."""
    workdir = workdir_for(escalation, item.product)
    if workdir is None:
        return _blocked(item, "workdir", "no workdir configured")
    branch = _branch_name(item.product, now_epoch)
    base = base_for(escalation, item.product)
    prep_code, prep_detail = runners.prepare_branch(branch, base, workdir)
    if prep_code != 0:
        return _blocked(item, "prepare-branch", prep_detail, branch=branch)
    env = agent_env(gh_config_dir=gh_config_dir, claude_dir=claude_dir,
                    origin=f"stack-dogfood:{item.product}", wave=_wave_id(item.product, now_epoch))
    argv = agent_argv(brief_path(claude_dir, item.product), dry_run=False)
    code, detail = runners.run_agent(argv, env, workdir)
    if code != 0:
        return _blocked(item, "agent", detail, branch=branch)
    # The branch was cut from origin/<base>, so that is what it is diffed against.
    base_ref = f"origin/{base}"
    changes = runners.changed_paths(workdir, base_ref)
    if changes is None:
        return _blocked(item, "changed-paths", CHANGES_UNREADABLE, branch=branch)
    if not changes:
        return {"product": item.product, "mode": item.mode, "action": "no-change",
                "reason": NO_CHANGE_REASON, "branch": branch}
    return _gate_push_and_open(item, config, escalation, runners, changes,
                               workdir=workdir, branch=branch, base_ref=base_ref,
                               claude_dir=claude_dir)


def _gate_push_and_open(item: WaveItem, config: LoopConfig, escalation: dict,
                        runners: "Runners", changes, *, workdir, branch: str,
                        base_ref: str, claude_dir) -> dict:
    """Gate the prepared change, then push the branch and open the DRAFT PR,
    each step only if the one before it passed."""
    gates = preflight(config, escalation, item.product, changes, workdir, base=base_ref,
                      leak_runner=runners.leak_sweep, test_runner=runners.run_tests)
    gate_dicts = [g.as_dict() for g in gates]
    if not all(g.ok for g in gates):
        failed = next(g for g in gates if not g.ok)
        return _blocked(item, failed.gate, failed.reason, branch=branch, gates=gate_dicts)
    push_code, push_detail = runners.push_branch(branch, workdir)
    if push_code != 0:
        return _blocked(item, "push-branch", push_detail, branch=branch, gates=gate_dicts)
    repo = repo_for(escalation, item.product)
    title = f"dogfood({item.product}): overnight fix for {len(item.findings)} finding(s)"
    body = brief_path(claude_dir, item.product)
    pr_code, pr_detail = runners.open_pr(draft_pr_argv(repo, branch, title, body), workdir)
    out = {"product": item.product, "mode": item.mode,
           "action": "opened-draft-pr" if pr_code == 0 else "blocked",
           "repo": repo, "branch": branch, "detail": pr_detail, "gates": gate_dicts}
    if pr_code != 0:
        out["blocked_on"] = "open-pr"
    return out


def run_item(item: WaveItem, config: LoopConfig, escalation: dict, runners: "Runners",
             *, claude_dir, gh_config_dir, live: bool, now_epoch: float) -> dict:
    """Process one wave item. ``brief`` products only ever get a written brief;
    a ``draft-pr`` product gets a dry-run summary unless ``live``. A live item's
    idea rounds are recorded as GRIP's own once its outcome is known."""
    write_brief(item, claude_dir)
    if item.mode != "draft-pr":
        return {"product": item.product, "mode": "brief", "action": "brief-written",
                "brief": str(brief_path(claude_dir, item.product))}
    if not live:
        return _dry_summary(item, escalation, brief_path(claude_dir, item.product))
    _clear_pick(claude_dir, item.product)
    result = _run_live_draft_pr(item, config, escalation, runners,
                                claude_dir=claude_dir, gh_config_dir=gh_config_dir,
                                now_epoch=now_epoch)
    return {**result, **_record_grip_work(item, result, claude_dir=claude_dir, now_epoch=now_epoch)}


# ---- GRIP's own record of the rounds the agent started --------------------

def _wave_id(product: str, now_epoch: float) -> str:
    """The id one night run of ``product`` tags its idea rounds with: the product and its branch's stamp."""
    return _branch_name(product, now_epoch).split("/", 1)[1]


def _clear_pick(claude_dir, product: str) -> None:
    """Remove an earlier night's pick file, so it is never read as tonight's."""
    try:
        pick_path(claude_dir, product).unlink(missing_ok=True)
    except OSError:
        pass


def _read_pick(path: Path) -> dict | None:
    """The agent's pick file as a dict, or None when it wrote none or it cannot be read."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _grip_outcome(result: dict, now_epoch: float) -> dict:
    """The item's outcome as a round card records it: action, gate, plain reason and pull-request link."""
    action = str(result.get("action") or "")
    reason = {"opened-draft-pr": "opened a draft pull request", "no-change": NO_CHANGE_REASON}.get(
        action, str(result.get("reason") or ""))
    return {"action": action, "gate": result.get("blocked_on"), "reason": reason,
            "pr": result.get("detail") if action == "opened-draft-pr" else None, "at": _iso(now_epoch)}


def _record_grip_work(item: WaveItem, result: dict, *, claude_dir, now_epoch: float) -> dict:
    """Record the idea rounds this item's agent started as GRIP's own (``lib/ultraideate.py``
    ``record_grip_work``): the outcome onto each round's card, then a picks row with chooser "grip" naming
    the idea in the agent's pick file when it wrote one that belongs to the round, then a signed IDR leaf
    for each new row, on this installation's decision chain. The runner does this, never the brief, so a
    round GRIP worked on is not left asking the operator to pick. Advisory: a failure is reported on the
    item and changes nothing else; a round whose row could not be written stays open, as before."""
    try:
        from lib import ultraideate
        root = Path(claude_dir)
        # A linked worktree's own idr.jsonl is empty (state/ is gitignored);
        # the signed leaf this writes belongs on the worktree's install, per
        # ``lib.claude_dir.install_dir`` -- everything else here (shortlists,
        # picks, rounds) stays under the caller's own ``claude_dir``.
        rounds = ultraideate.record_grip_work(
            _wave_id(item.product, now_epoch), _grip_outcome(result, now_epoch),
            pick=_read_pick(pick_path(claude_dir, item.product)),
            shortlists_path=root / "logs" / "ultraideate-shortlists.jsonl",
            picks_path=root / "logs" / "ultraideate-picks.jsonl",
            rounds_dir=root / "state" / "ultraideate" / "rounds",
            idr_path=install_dir(root) / "state" / "precog" / "idr.jsonl")
    except Exception as exc:  # noqa: BLE001 -- bookkeeping never changes what the night run did
        return {"grip_record_error": f"{type(exc).__name__}: {exc}"}
    return grip_record_summary(rounds)


def grip_record_summary(rounds: list) -> dict:
    """What the item says about GRIP's record of its rounds: those it now covers, and every write or seal
    that failed, named, so a failed write is never reported as a recorded round (Codex on GRIP#10379). A
    round that already held GRIP's row is covered, and is not an error."""
    out: dict = {}
    covered = [r["run_id"] for r in rounds if not r.get("error")]
    errors = [f"{r['run_id']}: {r['error']}" for r in rounds if r.get("error")]
    unsealed = [f"{r['run_id']}: {r['seal'].get('reason', '')}" for r in rounds
                if r.get("seal") and not r["seal"].get("ok")]
    for key, value in (("grip_rounds", covered), ("grip_record_error", "; ".join(errors)),
                       ("grip_seal_error", "; ".join(unsealed))):
        if value:
            out[key] = value
    return out


def _live_gate_skip_reason(config: LoopConfig, now_epoch: float, *,
                           claude_dir, ignore_schedule: bool) -> str | None:
    """Why a LIVE wave must not fire now, or ``None`` to proceed.

    Order is load-bearing. The operator brakes (weekly-spend throttle, global
    outbound-stop, STOP marker, a disabled or past-deadline config) win first,
    via ``should_run`` -- a halt always reports before the clock. Then the
    scheduled-hour window: a late launchd wake outside the configured hour is
    declined (GRIP#9275), unless ``ignore_schedule`` is set for a deliberate
    manual ``--live`` run (``full-power-stop-override``: the operator keeps an
    explicit override rather than being auto-limited by the clock)."""
    from .loop import local_civil_time, should_run, within_schedule_window
    gate = should_run(config, now_epoch=now_epoch, claude_dir=claude_dir)
    if not gate.fire:
        return gate.reason
    if not ignore_schedule and not within_schedule_window(config, now_epoch):
        local_hhmm = local_civil_time(now_epoch).strftime("%H:%M")
        return (f"off-schedule wake at {local_hhmm} local (scheduled hour "
                f"{config.schedule_hour:02d}); live escalation skipped -- the "
                f"check phase is the fallback, pass --ignore-schedule to override")
    return None


def run_wave(config: LoopConfig, escalation: dict, *, now_epoch: float,
             claude_dir=None, gh_config_dir=None, live: bool = False,
             ignore_schedule: bool = False,
             runners: "Runners | None" = None) -> dict:
    """Process every planned item, capped at ``config.max_prs_per_run`` opened
    draft PRs. Dry-run (the default) opens nothing. In LIVE mode the operator
    brakes are honoured first (the weekly-spend throttle, the global
    outbound-stop, the STOP marker, a disabled or past-deadline config), then
    the scheduled-hour window: if the gate is shut, nothing is planned or pushed.

    ``ignore_schedule`` (default ``False``) is the operator override: it relaxes
    ONLY the scheduled-hour window, never a brake, so a deliberate manual
    ``--live`` run proceeds off-hour while the launchd job (which never passes
    it) still falls back to check-only on a late wake. One JSON line is appended
    to the loop log. There is no merge path here, by construction."""
    claude_dir = claude_dir or get_claude_dir()
    if live:
        skip_reason = _live_gate_skip_reason(
            config, now_epoch, claude_dir=claude_dir, ignore_schedule=ignore_schedule)
        if skip_reason is not None:
            summary = {"at": _iso(now_epoch), "phase": "escalate", "live": True,
                       "fired": False, "reason": skip_reason, "opened": 0, "items": []}
            _log(claude_dir, summary)
            return summary
    runners = runners or default_runners()
    items = plan_items(config, claude_dir)
    results: list[dict] = []
    opened = 0
    for item in items:
        if item.mode == "draft-pr" and live and opened >= config.max_prs_per_run:
            results.append({"product": item.product, "mode": item.mode,
                            "action": "skipped", "reason": "max_prs_per_run reached"})
            continue
        result = run_item(item, config, escalation, runners, claude_dir=claude_dir,
                          gh_config_dir=gh_config_dir, live=live, now_epoch=now_epoch)
        if result.get("action") == "opened-draft-pr":
            opened += 1
        results.append(result)
    summary = {"at": _iso(now_epoch), "phase": "escalate", "live": live,
               "opened": opened, "items": results}
    _log(claude_dir, summary)
    return summary


# ---- default (live) runners ----------------------------------------------

def _run(argv, *, cwd=None, env=None, timeout=1800):
    import subprocess
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout,
                              capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    detail = (proc.stdout.strip() or proc.stderr.strip() or "no output")[:200]
    return proc.returncode, detail


def _capture(argv, *, cwd=None, timeout=300) -> tuple[int, bytes]:
    """Run ``argv`` and return its exit code and its WHOLE stdout as bytes.

    ``_run`` keeps a 200-character summary, which is right for a status line
    and wrong for data: the changed-file list used to come through it, so only
    the first ~200 characters of file names were swept and docs-checked, and an
    empty diff arrived as one path named "no output" (the GRASP night run of
    2026-12-03). A command that cannot start is exit 1 with no output."""
    import subprocess
    try:
        proc = subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return 1, b""
    return proc.returncode, proc.stdout


def parse_name_status(raw: bytes) -> list[Change] | None:
    """``git diff --name-status --no-renames -z`` output as ``Change`` entries.

    The NUL-separated form carries any file name byte for byte, with no quoting
    to undo. Empty output is an empty change; output that does not pair into
    status and path is ``None``, so the caller fails closed."""
    fields = raw.decode("utf-8", errors="surrogateescape").split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        return None
    pairs = list(zip(fields[::2], fields[1::2]))
    if any(not status or not path for status, path in pairs):
        return None
    return [Change(status, path) for status, path in pairs]


def _default_changed_paths(cwd, base: str = "origin/main", head: str = "HEAD") -> list[Change] | None:
    """Every file the prepared branch changed against the product repo's base,
    not just the last commit -- so a multi-commit fix is swept and docs-checked
    in full. This matters because the docs-profile check is the only push gate
    for a docs repo; a last-commit-only diff would let an earlier commit's file
    past it. The three-dot form is the PR's own file set (merge-base diff);
    ``base`` is assumed current in the clone. Renames are listed as a deletion
    plus an addition, so a renamed file is swept in full. ``[]`` means the
    branch changed nothing; ``None`` means git could not say."""
    code, out = _capture(["git", "diff", "--name-status", "--no-renames", "--no-color",
                          "-z", f"{base}...{head}"], cwd=cwd)
    if code != 0:
        return None
    return parse_name_status(out)


def _read_blob(cwd, ref: str, path: str) -> str | None:
    """A file's committed text at ``ref``: the bytes a push publishes, read
    through git, so uncommitted edits in the working folder are never swept in
    place of what is pushed. ``None`` when git has no such file there, and also
    when the bytes are not UTF-8: a lossy decode would turn a name stored in
    another encoding into replacement characters the shield can never match, so
    the sweep fails closed on such a head file (and reads such a base as empty,
    the stricter reading), as the old whole-file check did."""
    code, out = _capture(["git", "cat-file", "blob", f"{ref}:{path}"], cwd=cwd)
    if code != 0:
        return None
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _merge_base(cwd, base: str, head: str = "HEAD") -> str | None:
    """Where the branch left ``base``: the commit the change is measured from."""
    code, out = _capture(["git", "merge-base", base, head], cwd=cwd)
    sha = out.decode("utf-8", errors="replace").strip()
    return sha if code == 0 and sha else None


def _public_scan():
    """The scan the gate applies: what ``redaction_shield verify --strict
    --profile public`` reports (the denylist, the PII floor and name-shaped
    spans), over the default denylist with the private overlay merged first.
    Raises when the denylist cannot load; the caller fails closed."""
    from redaction_shield import PROFILE_PUBLIC, Shield, load_denylist
    return Shield(load_denylist(), profile=PROFILE_PUBLIC).residue


def _finding_key(span) -> tuple:
    return span.category, span.original


def split_findings(base_spans, head_spans) -> tuple[list, list]:
    """Split the head's findings into those the change ADDS and those already
    on the base, counted per finding: a finding the base holds once and the
    head holds twice yields one of each."""
    remaining = Counter(_finding_key(span) for span in base_spans)
    introduced, preexisting = [], []
    for span in head_spans:
        key = _finding_key(span)
        if remaining[key] > 0:
            remaining[key] -= 1
            preexisting.append(span)
        else:
            introduced.append(span)
    return introduced, preexisting


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def _group(path: str, text: str, spans) -> list[dict]:
    """One record per distinct finding in a file: path, category, a digest of
    the matched text and the lines it is on. Never the text itself, which would
    carry the leak into the log."""
    groups: dict = {}
    for span in spans:
        key = (span.category, _digest(span.original))
        record = groups.setdefault(key, {"path": path, "category": key[0],
                                         "digest": key[1], "lines": []})
        record["lines"].append(text.count("\n", 0, span.start) + 1)
    return list(groups.values())


def _named(records) -> str:
    shown = "; ".join(f"{r['path']} line(s) {', '.join(map(str, r['lines']))} "
                      f"({r['category']}, digest {r['digest']})"
                      for r in records[:REASON_FINDINGS_SHOWN])
    more = len(records) - REASON_FINDINGS_SHOWN
    return shown + (f"; and {more} more" if more > 0 else "")


def _hits(records) -> int:
    return sum(len(r["lines"]) for r in records)


def _sweep_verdict(swept: int, deleted: int, unresolved: list, introduced: list,
                   preexisting: list) -> tuple[int, str, list]:
    old = (f"{_hits(preexisting)} finding(s) already on the base are not counted "
           f"and are listed under preexisting")
    unread = (f"{len(unresolved)} changed path(s) could not be read at the head, so they were "
              f"not swept (fail-closed): {unresolved[:5]}")
    if introduced:  # a block for new findings still names the paths it could not read (#10376)
        also = f"; and {unread}" if unresolved else ""
        return 2, (f"{_hits(introduced)} new finding(s) the change adds: "
                   f"{_named(introduced)} -- {old}{also}"), preexisting
    if unresolved:
        return 1, unread, preexisting
    return 0, (f"{swept} file(s) swept, no finding the change adds; {old}; "
               f"{deleted} deleted path(s) need no sweep"), preexisting


def sweep_changes(changes, *, base_ref: str, head_ref: str, read_blob, scan) -> tuple[int, str, list]:
    """Sweep every changed file and block only on what the change adds.

    Each file is scanned as committed at ``head_ref`` and at ``base_ref``; the
    head's findings that the base already held are pre-existing (published
    before this change) and are returned, grouped, as the third element. A
    deleted file needs no sweep. A file that cannot be read at the head is
    unresolved, and the sweep fails closed. An added file has no base, so all of
    its findings are new; a base copy that cannot be read counts as empty, the
    stricter reading. Exit 2 means new findings, 1 unresolved paths, 0 clean."""
    swept, deleted, unresolved, introduced, preexisting = 0, 0, [], [], []
    for change in changes:
        if change.deleted:
            deleted += 1
            continue
        head = read_blob(head_ref, change.path)
        if head is None:
            unresolved.append(change.path)
            continue
        head = unicodedata.normalize("NFC", head)  # span offsets index NFC text
        base = "" if change.status == "A" else (read_blob(base_ref, change.path) or "")
        new, old = split_findings(scan(base), scan(head))
        introduced += _group(change.path, head, new)
        preexisting += _group(change.path, head, old)
        swept += 1
    return _sweep_verdict(swept, deleted, unresolved, introduced, preexisting)


def _default_leak_sweep(changes, cwd, base: str, *, head: str = "HEAD",
                        scan=None) -> tuple[int, str, list]:
    """The live leak sweep: the change between where the branch left ``base``
    and ``head``, through the public shield (``_public_scan``). Fails closed
    when the shield cannot load its denylist or the merge base cannot be
    found. ``scan`` is injectable so tests never depend on this machine's list."""
    if scan is None:
        try:
            scan = _public_scan()
        except Exception as exc:  # any failure to load the list must block, never pass
            return 1, (f"the leak shield could not load its denylist "
                       f"({type(exc).__name__}), so nothing was swept (fail-closed)"), []
    base_ref = _merge_base(cwd, base, head)
    if base_ref is None:
        return 1, (f"could not find where the branch left {base}, so nothing was "
                   f"swept (fail-closed)"), []
    return sweep_changes(changes, base_ref=base_ref, head_ref=head,
                         read_blob=lambda ref, path: _read_blob(cwd, ref, path), scan=scan)


def _default_prepare_branch(branch, base, cwd) -> tuple[int, str]:
    """Create an isolated branch off the product repo's FRESH base, checked out
    so the agent commits onto it and the clone's base stays clean. Fetch first
    so the base is current."""
    code, detail = _run(["git", "fetch", "origin", base], cwd=cwd)
    if code != 0:
        return code, detail
    return _run(["git", "checkout", "-B", branch, f"origin/{base}"], cwd=cwd)


def tests_env(gh_config_dir, base: dict | None = None) -> dict:
    """The environment the product's tests run in. They execute code the agent wrote, such as a new test or a
    ``conftest.py``, so they get the agent's credential strip: every GitHub token removed, ``GH_CONFIG_DIR``
    pointed at an empty folder and terminal prompts off. Code the agent wrote can then no more push, or read
    a token, at test time than the agent could (AGORA on GRIP#10380)."""
    env = dict(os.environ if base is None else base)
    for var in GH_TOKEN_VARS:
        env.pop(var, None)
    env["GH_CONFIG_DIR"] = str(gh_config_dir)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_tests(cmd, cwd):
    """The product's test command under ``tests_env``, with a fresh empty ``GH_CONFIG_DIR`` that is removed
    when the run ends, so nothing accumulates and nothing carries over between runs."""
    argv = cmd if isinstance(cmd, list) else ["bash", "-lc", cmd]
    with tempfile.TemporaryDirectory(prefix="grip-tests-gh-") as gh_dir:
        return _run(argv, cwd=cwd, env=tests_env(gh_dir))


def default_runners() -> "Runners":
    """The live side-effect boundaries. Only reached when ``run_wave(live=True)``.
    The agent runs under its stripped env, and so do the product's tests, which
    run code the agent wrote (``tests_env``); the runner's own calls (prepare the
    branch, leak sweep, push, gh) use the ambient environment, which is
    where the credentials are -- so only the runner can push.
    """
    return Runners(
        run_agent=lambda argv, env, cwd: _run(argv, cwd=cwd, env=env),
        leak_sweep=_default_leak_sweep,
        run_tests=_run_tests,
        open_pr=lambda argv, cwd: _run(argv, cwd=cwd),
        changed_paths=_default_changed_paths,
        prepare_branch=_default_prepare_branch,
        push_branch=lambda branch, cwd: _run(["git", "push", "origin", branch], cwd=cwd),
    )
