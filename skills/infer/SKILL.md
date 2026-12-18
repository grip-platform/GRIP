---
name: infer
description: Reduces fresh metadata-only GRIP idle observations into an unknown-safe, dry-run interruption verdict. Use when the operator invokes /infer or when a harness needs the shared session.idle observation contract.
status: Active
version: 1.0.0
triggers:
  - /infer
  - interruption inference
  - session.idle observation
integrates:
  - busy
  - afk
  - steering-sessions
see_also:
  - continue
---

# /infer — observe before interrupting

Read one session's observable GRIP state and report whether an interruption would
be justified. This is not presence detection. `operator_presence` is always
`unknown`, including after a fresh observation.

## Scope and ownership

`lib/interruption_inference.py` owns the reducer and `bin/grip-infer` exposes it.
The pending-question store owns incident resolution. Assistant-response recency,
a `response_id`, silence, and the absence of new events never resolve a question
or prove that a human is present.

The command does not read transcripts, chat history, WhatsApp history, or message
bodies. It calls no model, network, transport, delivery worker, or retry path.
It does not create another event store. The shared Stop marker carries the newest
allowlisted observation beside the existing infinite-cycle fields.

## Procedure

1. For the current session, run `bin/grip-infer status`. For a named session, run
   `bin/grip-infer status --session <session-id>`.
2. Report the JSON verdict without upgrading it into a claim about human presence.
3. Treat `would_notify` as a dry-run decision only. Do not send, schedule, or retry
   an alert from this skill.
4. Leave question resolution to an actual answer, withdrawal, or expiry recorded
   in the pending-question store.

The Stop hook and optional OpenCode adapter record observations through:

```bash
bin/grip-infer event
```

That subcommand accepts one JSON object on standard input. It is an adapter
boundary, not a prompt or a free-form operator command.

## Event and verdict contract

An external event requires exactly these required metadata fields:

- `event`, whose value is `session.idle`
- `session_id`
- `source`
- `event_id`
- `observed_at`, as finite Unix seconds

Only `question_id` and `response_id` are optional additional inputs. All other
payload fields are discarded. Missing, malformed, stale, or future observations
produce an unknown interruption verdict. Observations older than 300 seconds are
stale. Identical events are idempotent, older events cannot replace newer ones,
and conflicting reuse of an event ID is rejected.

A fresh observation with no tagged open question earns `none`. A live tagged
question earns `would_notify` unless `/busy` or `/afk` earns `hold`. An answered,
withdrawn, expired, missing, or cross-session question never earns an interruption.
A malformed observation always leaves the verdict `unknown`.

Every alert remains `mode: dry-run` and `delivery: disabled`. Its deduplication key
is stable per session and question, not per idle event. No notice attempt is
consumed by a hold.

## Examples

### Read the current session

```text
/infer
```

Run `bin/grip-infer status` and report the verdict. If no current session ID is
available, the result remains unknown rather than guessing a session.

### Inspect another session

```text
/infer 5ddf8b0f-f69b-4a76-a5de-27158f280661
```

Pass that ID to `--session`. Do not inspect its transcript or infer activity from
its last assistant response.

### Interpret a dry-run notification decision

A fresh tagged observation and a matching open pending question can produce
`decision: would_notify` and `would_interrupt: true`. This still sends nothing.
The same state under `/busy` produces `decision: hold` and spends no attempt.

## Privacy and failure boundaries

Observation writes are locked atomic merges. A write without optional fields does
not erase `transcript_path`, `cwd`, `claude_pid`, `cycle`, or inference tags already
present in the shared marker. Response text and transcript paths never cross the
OpenCode adapter's spawn boundary.

Helper failure, timeout, malformed input, or uncertain delivery never becomes
evidence of presence. The adapter does not retry. Failure leaves the harness
running and the interruption verdict unknown where no valid observation exists.

## Verification and falsification

```bash
bin/grip-test -q tests/test_interruption_inference.py tests/test_grip_infer_plugin.py tests/test_stop_idle_marker.py
bin/grip-py lib/skill_lint.py check skills/infer
node integrations/opencode/verify-grip-infer.mjs integrations/opencode/grip-infer.js
```

This skill is wrong if it claims human presence or resolves an incident from response
recency. It is also wrong if it reads conversation content, enables delivery, retries
uncertainty, or loses existing Stop-marker fields. Measure valid observations and
truthful verdicts, never notification count.
