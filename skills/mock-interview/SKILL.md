---
name: mock-interview
description: "Rehearses an interview or meeting live and typed, one question at a time. A counterpart persona asks questions built from a /preparing-meetings brief, the operator answers in chat, and bin/grip-mock-interview checks every answer with no model before any feedback, so the grade never rests on praise. Use when the operator types /mock-interview, asks to rehearse, practise or run a mock interview or call, or wants to drill the questions a meeting brief predicts."
status: Active
version: 0.1.0
created: 2026-12-04
user_invocable: true
command: mock-interview
triggers:
  - /mock-interview
  - mock interview
  - rehearse the call
  - practise the meeting
see_also:
  - preparing-meetings
  - hitl
  - asking-users
  - creating-wizards
  - knife-fight
  - proving-ground
---

# Mock interview

## What it does

A simulated counterpart asks one question at a time from a /preparing-meetings brief.
The operator answers in chat, and the engine checks the answer without a model.
The operator rates the answer before seeing feedback grounded in those checks.
The operator then chooses to retry, move on, try a harder follow-up or stop.
The rehearsal ends with a scorecard comparing first and final attempts.

Rehearsals name real people, so sessions live under the backup root and never in a repository.
Find that root with `bin/grip-mock-interview where`.
The persona plays a role, never the named person.

## Step 0: set up

Ask at most three setup questions, once each.
Ask for the brief path, the persona preset and the mode.
Use any answers already supplied instead of asking again.
The persona presets are sceptic, friendly and rushed.
The modes are rehearse, swap and both.

Start the session with the selected values and a recorded seed.

```bash
bin/grip-mock-interview start <brief> --slug <slug> --persona <p> --mode <m> --n 8 --seed <number>
```

The command prints the session folder.
Read `deck.json` from that folder, and use that deck for every check.

## The rubric comes first

Show `deck["rubric"]` before asking the first question.
Explain which criteria apply to each question kind.
Keep those criteria visible, so grading is never improvised later.

## The live loop

Follow these steps for each question in deck order.
Keep its question id and attempt number attached to every answer and result.

1. Log a question event: `bin/grip-mock-interview log <session> '{"type": "question", "id": "<qid>", "question": "<text>"}'`.
2. Show the question fogged with `bin/grip-mock-interview fog "<question>"` until the operator types ready.
3. Reveal the question plainly with its word budget.
4. Take the operator's next chat message as the answer, exactly as written.
5. Write the answer to `<session>/answer-<qid>-<attempt>.txt`, then log an answer event with its text, question id and attempt number.
6. Run the check before giving any feedback:

```bash
bin/grip-mock-interview check <session>/deck.json <qid> --answer-file <session>/answer-<qid>-<attempt>.txt
```

7. Log a check event holding the returned result and the same attempt number.
8. Ask for a self-rating from 1 to 5 and log a rating event.
9. Give the feedback described below.
10. Ask the control question, then log a control event with the operator's choice.

## Feedback

Lead with the check's flags verbatim.
Show the countdown as "words used of budget", using the check's word count and budget.
Then give three parts: what worked, what to cut and one stronger version labelled "Suggestion".

Describe what worked using passed checks only, with evidence for each claim.
Never praise an answer the check failed.
Use the flags and notes to explain what to cut.
Run `check` on the stronger version before showing it.
Show that version only when it passes with no flags.
Keep the suggestion separate from the operator's logged answer.
A blank answer fails with the flag "no answer" and earns nothing.
If the operator disputes a flag, log a dismiss event naming it.
The scorecard counts dismissals as the checks' measured precision.

Name every disagreement between the self-rating and the check.
Highlight a rating of 4 or 5 against a failed check.
Highlight a rating of 1 or 2 against a passed check.
Never contradict a flag.
When the check passed but `credit` is False, say the answer echoed the brief without a stake for the counterpart.

## The control

Use one AskUserQuestion with this exact payload.

```json
{"questions": [{"question": "What next for this question?", "header": "Next step", "multiSelect": false, "options": [{"label": "Retry", "description": "Answer the same question again; the retry is compared with this attempt."}, {"label": "Next", "description": "Move to the next question in the deck."}, {"label": "Harder follow-up", "description": "Open a door: decision, trade-off or aftermath."}, {"label": "Stop and score", "description": "End the rehearsal and build the scorecard."}]}]}
```

Retry keeps the same question id and increases its attempt number.
Next advances to the next question in the deck.
Harder follow-up asks one of the follow-ups below.
Stop and score ends the loop immediately.

## Harder follow-ups

Prefer the follow-up the answer itself earns.
It challenges an unsupported number, asks about the rest of a ratio, or asks for the exception to an absolute word.

```bash
bin/grip-mock-interview press <session>/deck.json <qid> --answer-file <session>/answer-<qid>-<attempt>.txt --level 0
```

Raise `--level` to 1, then 2, for each further follow-up on the same question.
When the operator wants a different kind of pressure, offer the doors decision, trade-off and aftermath:

```bash
bin/grip-mock-interview follow-up <session>/deck.json <qid> <door>
```

Log each follow-up as a note event, and check its answer with the parent question's id.
Neither command adds a fact of its own, and the persona keeps every claim within the brief.

## Outside judge, on request

Use an outside judge only when the operator asks.
Say it costs a few cents and about a minute.
Build the prompt with `bin/grip-mock-interview judge-prompt`, which always redacts it.
Send the prompt through `bin/grip-sovereign-council "<prompt>"`.
Log the response as a judge event with its grade and seal.
Keep the mechanical flags visible alongside the judge's view.

## Ending

Run `bin/grip-mock-interview scorecard <session>` and show the scorecard.
Compare the first and final attempts without hiding failed checks.
Follow [reference.md](reference.md) for the closing touches and the prediction.
If the engine cannot run, rehearse from the brief by hand with the same loop, and say plainly that no check ran.

## Honest limits

The checks find quoted phrases, numbers absent from the brief, missing evidence and off-topic answers.
They check a number by its value, not its unit.
They cannot judge tone, truth or persuasion.
The persona is simulated and uses only the brief.
It must never invent facts about the real counterpart.

## Falsification

The rehearsal is wrong if fewer than 3 of 8 rehearsed questions come up in substance over five real meetings.
It is also wrong if the operator's self-ratings agree with the checks less than half the time.

## Provenance

Built on 2026-12-04 for V>> through /connect, with the rules in [build-record.md](build-record.md).
grok-4.20 (non-reasoning) planned this playbook, GPT-6 Astra wrote it through Codex, and DeepSeek v4 Pro reviewed it.
Claude Opus 5.5 corrected the check command, the lists and this provenance, and added the press follow-ups.
