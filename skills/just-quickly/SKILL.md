---
name: just-quickly
description: Executes one bounded read-and-write side request while preserving the primary task, or records a durable reminder through existing steering. Use when the operator invokes /just-quickly, says "just quickly", or uses "btw" as a side-request marker.
status: Active
version: 1.0.0
triggers:
  - /just-quickly
  - just quickly
  - btw
integrates:
  - steering-sessions
see_also:
  - continue
  - steer
---

# /just-quickly — one side request, then back

Handle a small side request without losing the primary task. This is GRIP's
read-and-write analogue of a side conversation. The native Claude Code `/btw`
command remains untouched.

## Scope and non-duplication

`/just-quickly` may execute one bounded action now. `/steer` only queues work
for later. Do not rebuild steering, create another inbox, or add a daemon.

A bounded action has one clear result and can be verified in the current turn.
It may read files, edit files, run focused tests, or answer a question. If the
request grows into a feature, loop, fleet, or investigation, stop and queue the
remaining work instead of expanding the side thread.

## Procedure

1. Preserve the newest explicit primary-task goal in one line. Use visible
   session context. If no primary goal is visible, say `Main task: not visible`
   rather than inventing one.
2. Classify the request as exactly one of `DO` or `REMIND`.
3. For `DO`, perform the single requested action with ordinary tools. For
   `REMIND`, persist the complete note through the existing steering inbox.
4. Verify only the side result. Run focused tests for code, read back an edit,
   or confirm the inbox row and its source. Do not run the whole project suite
   unless the side request explicitly concerns the full suite.
5. Return to the primary goal and name the next primary-task action when it is
   visible. Do not silently make the side request the new primary goal.

### The reminder route

Use this existing route from the repository root:

```bash
bin/grip-py lib/session_steer.py inbox-send "<complete reminder>" --source just-quickly
```

Keep the reminder complete enough to act on without this conversation. Never
run `inbox-collect` from this skill because collection drains the shared inbox.
Use `/steer enhance` for a general enhancement queue item and `/steer fix` for
a fix that must interrupt the next wave pause.

## Read-and-write boundaries

Read-and-write means normal repository work is allowed. It is not blanket
permission for risky actions.

- Do not mutate git history, commit, push, merge, rebase, or switch branches.
- Do not enable delivery, change schedulers, send messages, or contact external
  providers. Obtain separate operator authorisation for that exact main-thread act first.
- Do not change permission, safety, ownership, or authentication controls.
- Do not perform destructive or irreversible actions.
- Do not edit files that another active thread is changing. Queue the request
  through `/steer` when a write conflict is plausible.
- Do not spawn a council, recursive loop, or agent fleet. A single explicitly
  requested sub-chat is a separate main-thread request, not a side-task default.

When any boundary applies, leave the primary task untouched and queue or refuse
only the unsafe part. Preserve every safe part of the request.

## Output and thread status

Follow canonical output style. Include one `Side result` line and one
`Main task` line so the reader can distinguish the two threads.

Immediately above **Where this stands**, add one skill-local label:

```text
[JUST_QUICKLY_THREAD | IDLE | DONE]
```

Use `DONE` only after the side result verifies. Use `QUEUED` when the request
was only persisted, and `BLOCKED` when a safety or scope boundary prevented it.
The middle value is `IDLE` after the side action ends and `BUSY` only in a live
progress update. Never infer another thread's status from silence.

This label is local to `/just-quickly`. It does not change the global canonical
output style or establish status for `MAIN_THREAD` or `BROLY_THREAD`.

## Examples

### Execute a small write

```text
/just-quickly Fix the broken relative link in docs/GETTING-STARTED.md and check only that link.
```

Edit the named file, verify the link target, report the result, and resume the
primary task. Do not turn the request into a documentation redesign.

### Preserve a reminder

```text
/just-quickly remind Remind me to add the answering thread and its observed status to canonical output style.
```

Persist the complete reminder with source `just-quickly`, read it back without
draining it, and return to the primary task.

### Decline side-thread expansion

```text
/just-quickly Refactor the memory subsystem and open a PR.
```

Do not start the refactor or PR from the side thread. Queue a bounded proposal
through `/steer enhance` and report `QUEUED`.

## Verification and falsification

Run the focused contract tests and strict-loader check after changing this
skill:

```bash
bin/grip-py -m pytest -q tests/test_just_quickly_skill.py
bin/grip-py lib/skill_lint.py check skills/just-quickly
```

This skill is wrong if side requests repeatedly displace the primary goal,
duplicate `/steer`, perform unsafe writes, lose reminders, or fabricate thread
status. Measure restored goals and verified side results, never invocation
count.

## Origin

Created on 2026-12-06 under the operator's explicit `V>>--<<V` creation
override. The usual independent-recurrence threshold is not claimed as evidence.
