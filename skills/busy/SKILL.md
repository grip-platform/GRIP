---
name: busy
description: Declares an explicit TTL-bounded interruption hold independent of /afk. Use when the operator invokes /busy, asks to hold non-urgent interruptions, or returns with /busy off.
status: Active
version: 1.0.0
triggers:
  - /busy
  - hold interruptions
  - busy off
integrates:
  - infer
  - afk
see_also:
  - back
---

# /busy — hold interruptions, not work

`/busy` is an explicit operator declaration that notices should wait. It does not
start an autonomous loop, change permission gates, or declare the operator absent.
It is independent of `/afk` and `/back`.

## Scope and lifecycle

The existing session-mode shim owns the marker at
`state/session/busy-mode.json`. The default TTL is 3600 seconds and the maximum is
43200 seconds. A live marker holds pending-question notices and changes an eligible
`/infer` dry-run decision to `hold`.

Parking and question recording continue. A hold consumes no notice attempt and no
retry. When the hold lifts, existing retry caps and retry intervals still apply.
Turning `/busy` off does not answer, withdraw, expire, or resolve any question.

A malformed, unreadable, inactive, expired, or TTL-less marker holds nothing.
Failure to read `/busy` does not disable the separate outbound transport brake or
turn an uncertain `/infer` observation into permission to interrupt.

## Procedure

Use these forms exactly:

| Invocation | Action |
|------------|--------|
| `/busy` | Run `bin/grip-mode busy on`. |
| `/busy on --ttl 1800 --note "focus"` | Activate with the supplied options. |
| `/busy status` | Run `bin/grip-mode busy status`. |
| `/busy off` | Run `bin/grip-mode busy off`. |

1. Run the matching `bin/grip-mode busy on|status|off` command.
2. On activation, confirm that the command reports `ACTIVE` and a live deadline.
   If it fails, report the error and do not claim that a hold exists.
3. On status, report the remaining TTL or `INACTIVE` without inferring presence.
4. On deactivation, confirm `DEACTIVATED`. Resume only the pre-existing notice
   machinery. Do not send an `/infer` alert or a summary of private activity.

Do not invoke `grip-afk`, `grip-yolo`, `/back`, a scheduler, or a delivery tool.
Do not create a second busy marker or another notification queue.

## Interaction with inference and AFK

`/busy` and `/afk` can hold notices independently. Clearing one does not clear the
other. `/busy` authorises no unattended work, while `/afk` has its own separate
continuation semantics.

For `/infer`, a fresh observation and matching open pending question produce
`decision: hold`, `would_interrupt: false`, and `reason: busy-mode` while busy is
live. `operator_presence` remains `unknown`. The alert remains a disabled dry run.
If the observation or question is invalid, busy does not repair that unknown verdict.

## Examples

### Hold interruptions for one hour

```text
/busy
```

This activates the existing marker with the default 3600-second TTL. Work and
pending-question recording continue without spending notice attempts.

### Hold interruptions for thirty minutes

```text
/busy on --ttl 1800 --note "focus"
```

The note is metadata for the operator. It is not a question answer or a delivery
instruction.

### Return to the existing notice schedule

```text
/busy off
```

This removes only the busy marker. It does not clear `/afk`, resolve a pending
question, or enable `/infer` delivery.

## Verification and falsification

```bash
bin/grip-test -q tests/test_pending_notice_owner.py tests/test_session_mode.py tests/test_interruption_inference.py
bin/grip-py lib/skill_lint.py check skills/busy
```

This skill is wrong if busy spends an attempt, survives past its TTL, or holds
without a valid live declaration. It is also wrong if busy changes AFK state,
resolves a question, or enables live alerts. Measure held and resumed notices with
unchanged attempt counters, never busy-invocation count.
