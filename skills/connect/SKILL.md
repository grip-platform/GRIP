---
name: connect
description: Pairs models, not people. One frontier model plans a small code change, a coding agent in another harness (Codex on the ChatGPT subscription) makes it in a sandboxed worktree, a check with no model proves it, and a reviewer from a third vendor reads the diff. Every step is sealed into a linked IDR leaf and said in a mesh room, under a per-run cost cap, time limits, a stop marker and a veto. Use when the operator invokes /connect, or asks for a change to be planned by one model, coded by another and reviewed by a third.
---

# /connect

`/connect` relays three one-shot seats from three vendors through a deterministic
conductor. It is the model-to-model counterpart of `/pair`, where a human holds one
seat. The conductor is plain code: no model sits between the seats, and no model
text ever reaches a shell string.

```bash
bin/grip-connect run "add mul(a, b) to lib/calc.py with a test" --file lib/calc.py --accept-open-reads
bin/grip-connect plan "<task>"          # admit and plan only; nothing is changed
bin/grip-connect plan --team "<task>"   # v2: plan by module through /meeting-minds; no coder runs
bin/grip-connect run --team "<task>" --accept-open-reads   # v2: plan, code each module, check, review
bin/grip-connect roster                  # the seats the role rule picks today, and why others lost
bin/grip-connect roster --reviewer moonshot/kimi-k3.1-pro   # dictate a seat; R1 to R5 still decide
bin/grip-connect status                  # recent runs and their outcomes
bin/grip-connect stop [RUN_ID]           # a running /connect stops within seconds (see Stop below)
bin/grip-connect verify RUN_ID           # every artefact against its signed leaf
bin/mesh room --room connect-<RUN_ID> tail 50   # --room goes before the subcommand
```

## The six steps

1. **Admit.** Check the stop marker and take the lock for the repository. The role
   rule picks the seats. A Codex home is chosen only if both of its windows have room
   and it holds no credits that Codex could fall back to. The worktree starts at a
   freshly fetched `origin/main`, under `~/.grip-worktrees/`, with every git-crypt
   path left out. `--hide GLOB` (repeatable) leaves out matching tracked files the
   same way, in the coder's worktree and in both test worktrees, and a plan that names
   one is refused. A glob that matches no tracked file refuses the run, and a
   submodule entry is never hidden. It is not
   confinement: `git ls-files` still names the files, `git show` and
   `git grep --cached` still read them, and reads outside the worktree stay open.
2. **Plan.** The planner gets the task, the tracked file list, the files named with
   `--file`, and the `--roots` it may touch, in one text-only call. It returns PLAN
   JSON. A plan that names CI, hooks, gates, rules, settings, agent instructions, an
   encrypted file, or a path outside `--roots` is refused, naming `--roots`. Outside
   GRIP, a run with no `--roots` refuses before the planner is even called, naming
   the repository's own tracked top-level folders to pick from; inside GRIP, the
   default stays `lib/,tests/,bin/,skills/,docs/,scripts/`.
3. **Run.** `codex exec` gets the plan on stdin in the worktree. The sandbox allows
   writes in the worktree only, the network is off, the environment is an allowlist,
   both API-key variables are blank, and `lib/openai_billing.check` passes the argv
   before it starts. A coder that cannot go on ends with `BLOCKED: <question>`, which
   the conductor posts as an `ask` before it ends the run.
4. **Check, with no model.** Git says what changed. Every change must be inside the
   plan, no binary file may change (its bytes never reach the diff), no changed
   symlink may point outside the worktree, and the diff must hold no credential-shaped
   string (it is scanned before it is stored, and a diff with a hit is stored masked).
   The change's own tests must pass on a clean
   checkout of exactly the staged tree, and fail on the base commit with the
   change's test files and test-support files (a `conftest.py`, a `tests/` helper)
   copied in. The tests run under `codex sandbox -P :workspace`.
5. **Review.** A reviewer from a third vendor reads the task, the plan, the check
   and the diff, and returns VERDICT JSON with a `PASS` or `CHANGES` verdict. A reply
   without one never approves: the next reviewer seat is asked. A concern blocks only
   when its quote is copied exactly from a changed line. Other concerns are recorded
   and do not block.
6. **Close.** A failed check or a blocking concern gets one repair round. A pass is
   committed on the local branch `connect/<RUN_ID>`, with trailers that name the
   three served models, and only if the committed tree is the tree the tests passed
   on. The conductor never pushes, opens a pull request or merges. Take the branch
   through `/finish` and AGORA like any other change.

Every git command the conductor runs has hooks switched off (`core.hooksPath=/dev/null`),
because it runs outside the sandbox and a coder could have rewritten a hook or a
script a hook calls. So the repository's own commit hooks do not run on a
`connect/` commit; its leak check and review happen when the branch goes through
`/finish`. Switching hooks off does not stop git's filter, diff and fsmonitor
commands, so admission refuses a repository whose git config runs any such command
other than `git-crypt` or `git-lfs`.

## The role rule

`config/connect-roles.json` lists the seats. `lib/connect_roles.py` checks every
planner, coder and reviewer triple and drops one that breaks a rule:

- **R1:** two seats share a vendor, or the planner and the coder share a harness.
- **R2:** GPT runs off the ChatGPT subscription, Claude runs on a paid key, or
  Claude takes the coder seat.
- **R3:** a metered or free model takes a seat with no token bound, a metered seat
  has no list price for both input and output, or its worst case at list price
  exceeds the per-run cap.
- **R4:** the coder's harness has no verified sandbox.
- **R5:** the seat has no headroom now, or it already failed in this run.

The best surviving triple wins on rank. Billing class breaks a tie: flat-rate first,
then free, then metered. `--coder codex-6.3` dictates GPT-6.3 Astra, the second coder
seat on the same subscription. Today that is Fable 5.2 to plan, Codex (GPT-6 Astra) to
code and DeepSeek v4 Pro to review. If both Claude seats fail, DeepSeek plans and
Gemini 4 Carbon reviews. Carbon's seat carries the list price that starts on 1 December
2026, 4 US dollars in and 20 out per million tokens, so the cost brake never reserves less
than a call can cost once the price doubles. Its output cap is 32,768 tokens, the floor
Google's Carbon migration guide gives. A seat that has already served is never replaced.

## Team runs (v2)

V>> decided on 2026-12-13 that /connect v2 splits a task by module, under one contract that
/meeting-minds writes, and that each module goes to its own text-only coder. `plan --team`
admits the run as `plan` does. It then sends the task and a 40,000-character context pack,
both through the shield, to one /meeting-minds meeting (`lib/connect_plan.py`). The
judge's pick is taken first, and a plan that fails the checks falls to the next mind.
The conductor then applies the run's own rules to every path the plan names, as `plan`
does: a path outside `--roots`, a protected, git-crypt or `--hide` path, or a plan it
cannot read is refused. A passing plan is sealed as the run's `team-plan` step, with the
paths it names, and `plan --team` stops there.

`run --team` goes on (`lib/connect_team.py`):

1. The planner's contract tests are written first, after the same checks a coder's files
   get, and sealed as `contract-tests`.
2. Every module is coded at the same time by its own text-only coder
   (`lib/connect_coders.py`), one seat each from Fable 5.2, GPT-6 Astra, Gemini 4 Carbon and
   Kimi K3.1 Pro, never the planning seat. Each prompt goes through the run's redaction
   shield, and a returned file that copies one of the shield's marks is refused. A coder
   whose model fails falls down its ladder, and a module whose whole ladder fails ends the
   run.
3. The conductor checks every returned file again, then writes them all with the safe
   writer, and seals the step as `code-<n>`, with hashes and model names, never code.
4. The v1 check runs unchanged on the whole change: only the plan's files, no credential,
   no binary, and the contract tests and any test file a module owns fail on the base and
   pass on a clean checkout of the head.
5. One reviewer reads the whole diff, quote-gated as in v1. Its company wrote no module,
   did not write the plan and did not judge the meeting, by the companies that actually
   served. When no reviewer is left, the run fails.
6. A failed check or a blocking concern starts one repair round. Every coder reads the
   check's faults and test output, and a reviewer's concern reaches only the coder whose
   file it names, at most 8,000 characters in all. A pass is committed on
   `connect/<RUN_ID>`, with a `Planned-By` trailer for the meeting, a `Coded-By` trailer
   for each module and a `Reviewed-By` trailer.

Like `run`, `run --team` needs `--accept-open-reads`, because the tests run code a model
wrote, and the test sandbox does not confine reads.

- The meeting and the coding round run under the run's brakes: a stop marker or a veto
  abandons them. Calls already sent may still finish, and a metered one may still be
  billed.
- Every metered call of a team run, the meeting's, the coders' and the reviewer's, reserves
  its worst case before it is sent, against the team-run cap (`lib/connect_meter.py`). The
  `team-plan` and `code-<n>` artefacts list what each step reserved. See the cost brake below.
- `--planner` and `--coder` are refused on a team run, because the meeting plans and the
  team codes. `--reviewer` still applies.
- A plan that gives one file to two modules is refused, even when the planner's own checks
  let it through.

## Dictate the seats

`--planner`, `--coder` and `--reviewer` on `run`, `plan` and `roster` name a seat
yourself instead of leaving it to the rule. A value is a seat id from
`config/connect-roles.json`, or any HAL model address in `config/model_catalog.yaml`,
such as `moonshot/kimi-k3.1-pro`. A dictated role keeps that one seat only, so it is
never swapped for another, and R1 to R5 still decide:

- A HAL model on the planner or reviewer seat makes one text-only call through
  GRIP's HAL registry (the `hal` transport), at temperature 1, with the role's
  bounds from the `dictated` table in the role file.
- A HAL model is free only on a local tier; every other HAL call is metered, whatever
  the catalogue's `paid` flag or `subscription` tier says. A metered seat needs a list
  price, from an override row under `dictated.prices` or from the published price
  `lib/hal/cost_tracker.py` bills, or R3 refuses it.
  It is never priced at zero.
- The seat's maker comes from the shared classifier in `lib/model_attribution.py`,
  never from the provider name, so Gemma through Ollama still counts as Google
  under R1. A model whose maker the classifier cannot name is refused.
- A HAL model on the coder seat is refused: it has no token bound (R3), and no HAL
  coder harness has a verified sandbox (R4). Codex stays the coder.
- Claude through HAL breaks R2 (the paid key), and so does GPT outside Codex on
  the subscription.

Run `roster` with the same flags first: it prints the dictated triple and every
rule it breaks, and an address that names nothing is refused with exit code 2.

## The brakes

- **Cost of a team run.** V>> set a separate cap of 10 US dollars for `run --team` and
  `plan --team` on 2026-12-14 (`team_run_cap_usd`). Every metered call reserves its worst
  case against it before it is sent: the meeting's advisor, minds and judge, every coder, and
  the reviewer. A worst case is reckoned as in v1, at HAL's published list price, and each
  call is priced by the cap its transport sends: Carbon 32,768 tokens, other council seats
  8,192, the chat transport 4,000, and the advisor the council's speaker cap. A HAL rung
  with no cap of its own (Kimi, DeepSeek) sends 32,768 tokens in a team run, so every worst
  case is a number. The subscription seats, Fable through `claude -p` and Astra through
  Codex, reserve nothing. A call that would pass the cap, or a metered model with no list
  price, is refused before it is sent. A coder or a mind then falls to its next rung, and the
  meeting to its next advisor or judge. Once a call returns, its reservation is settled to
  what its provider billed, by the token usage the council's and HAL's calls report
  (`lib/call_usage.py`), so a large run does not fill the cap with worst cases nobody paid.
  Output is read at the largest of the counts a provider gives, so hidden thinking can only
  raise a bill. A call with no usage, or a timeout, keeps its worst case. Inside a metered
  call, a model HAL refuses with `provider_pin_violation` is not sent again through the
  gateway, so one reservation stands for one paid attempt (GRIP#10881). A full worst case
  is about 9 US dollars: about 4 for
  the meeting and about 2.3 for each round of coders. Watch whether the 32,768-token cap cuts
  off long reasoning: a v1 DeepSeek review needed 64,000.
- **Cost.** A metered call reserves its worst case before it is sent: the prompt's
  bytes at the input price plus the output cap at the output price. The run's cap is
  1.15 US dollars, so a run with Claude down still reaches Gemini 4 Carbon: DeepSeek
  planning reserves up to 0.33 and Carbon reviewing up to 0.78 (under the earlier cap
  of 0.75, Carbon could never be reserved after DeepSeek, and Grok 4.6 reviewed
  instead). The cap does not fund a repair round's second review on that path; at worst
  case that needs about 1.89. In a v1 run the reservation stands, because the v1
  conductor never settles it to the usage the call reported. The cap is a worst case,
  not expected spend: DeepSeek v4 Pro spends its output cap on hidden reasoning before
  it answers, so its seats carry a 64,000-token cap (a
  16,384 cap returned no answer for a 13 KB review prompt on 2026-10-05), which is
  0.25 US dollars of output at its peak price. The two live runs of 2026-11-11 reserved
  0.04 US dollars each with the earlier, smaller caps. Amounts here are written in words
  because Claude Code replaces a dollar sign followed by a digit with a skill argument.
- **Time.** Plan 900 seconds, run 1,200, check 300 (half each for the head and the
  base), review 900.
- **Stop.** `grip-connect stop` sets `state/connect/STOP`, or `STOP-<RUN_ID>` for
  one run. The conductor checks it between steps, every five seconds during every
  seat call and test run, and once more before the commit. It kills the process
  group it started for the coder and the tests. A planner or reviewer call is
  abandoned instead, because its answer can no longer change anything. In a team run, the
  meter also asks before every call of the meeting and the coders. Once a stop or a veto
  is seen, no further call is sent (GRIP#10685). A `claude -p` or `codex exec` seat
  already running is ended with its whole process group within five seconds, or ten if
  it ignores SIGTERM. It takes longer only where a child has left the group, or where
  nothing collects ended processes. An HTTP call already sent runs to its read timeout
  (GRIP#10770).
- **Veto.** `bin/mesh room --room connect-<RUN_ID> veto <seq> "<why>"` stops the
  run. The room can stop a run and never advance one. The conductor reads only
  `veto` rows.

## The record

Each step writes an artefact to `state/connect/runs/<RUN_ID>/` and a signed IDR leaf
on the shared chain that holds the artefact's hash and the previous leaf's id. A
leaf holds hashes, ids and model names only, never prose. `grip-connect verify`
re-hashes every artefact against the hash its leaf signed, and each stored diff
against the hash its check signed. It checks the links, requires every signature to
read `VERIFIED` (a signature it could not check is a problem, never a pass), requires
the record to end at a signed `close`, and compares the run's leaves with the shared
chain, so a step cut from the end of the local record still shows. A veto is sticky:
once read, it holds for the rest of the run.

## Honest limits of this first build

- **One-shot seats only.** There is no stateful foreign peer, no serve or attach
  mode, no turn-taking, and no seat posts to the mesh itself. The `BLOCKED` count
  measures whether turn-taking is needed (the turn-taking follow-up issue).
- **Reads are not confined, so a run must accept that.** The Codex sandbox blocks
  writes outside the worktree and every network call, but a coder can still read
  files outside it, such as login tokens or unlocked encrypted files in the main
  checkout, and a prompt-injected coder could send them to its vendor. So `run`
  refuses unless `--accept-open-reads` is passed for that run, and the admit record
  says it was. `plan` runs no coder and needs no flag. GRIP#9154 tracks real read
  confinement. `/tmp` and `$TMPDIR` stay writable for the test run. These were
  measured on codex-cli 0.156.1 on 2026-11-11.
- **Small changes only.** A change of more than 1,000,000 bytes fails the check
  before its diff is read, and a reviewer's prompt is bounded at 30,000 bytes.
- **Python tests only.** The check runs pytest files named `test_*.py`.
- **A coder that exits non-zero ends the run.** There is no retry on another Codex
  home within one run.
- **The first Codex home is never a coder.** It is the council's own seat. List more
  reserved homes, such as the PR-review seat, in `GRIP_CONNECT_RESERVED_HOMES`, or pin
  one with `GRIP_CONNECT_CODEX_HOME`.
- **No acceptance measurement yet.** The `relay-10` test (five live runs and five
  planted defects) is a tracked follow-up, and so is the nightly model bake-off.

Design: Fable 5.2's position of 2026-11-11, sealed by the `/ultraplan` trio, and the
operator's picks the same day. Code: `lib/connect.py`, `lib/connect_roles.py`,
`lib/connect_check.py`. Tests: `tests/test_connect.py`.
