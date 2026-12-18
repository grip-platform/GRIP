# Mock interview reference

## Persona presets

The sceptic, friendly and rushed presets come from `deck["persona"]`,
and stay in character while adapting the next question to the last answer.
Factual claims use only the brief or carry the tag [simulated],
and never invent facts about the real counterpart.

## Stage directions and backchannel

The persona may add one short italic stage direction, such as *glances at the clock*,
and a backchannel aside about the answer, never the person.
Both stay off in quiet mode.

## Feedback styles

After `bin/grip-mock-interview check`, show the flags first,
then two or three possible counterpart reactions without replacing those flags.
Silent-movie style presents the same feedback as title cards
between two rules of dashes.

## Modes

In rehearse mode, the operator answers the deck,
while swap lets them ask the brief's questions-to-ask for brief-only persona answers labelled simulated.
In both mode, the operator types the other side's line
and then their reply.

## Generated questions

On request, outside models receive a redacted brief and propose questions,
which `bin/grip-mock-interview merge` adds with the label simulated.
Never send an unredacted brief.

## Breaks

Typing tea parks the rehearsal on a quiet pause screen,
while a hidden text-adventure break offers three short rooms before returning to the same question.
Log a note event for each break
with `bin/grip-mock-interview log`.

## Quiet mode

A typed rehearsal makes no sound, so quiet mode turns off
stage directions, asides, title cards and fog.
The checks from `bin/grip-mock-interview check` never turn off.

## Closing touches

The closing sequence preserves the final answers and their checks.
Follow this order.

1. Run `bin/grip-mock-interview weakest` for the last word,
   then ask that question once more.

2. Run `bin/grip-mock-interview scorecard` for the scorecard card,
   showing one row per question.
   Each row shows words against budget, flags, self-rating
   and a time-to-answer vine.

3. Run `bin/grip-mock-interview best` for the highlight reel,
   quoting the best answer word for word.

4. Run `bin/grip-mock-interview cheatcard` for the cheat card
   to read just before the call.

5. Run `bin/grip-mock-interview ticket` for the practice ticket.

6. Run `bin/grip-mock-interview sigil` for the earned sigil.
   It refuses unless at least three questions were asked, one of them an objection,
   talking point or pointed question, and every final answer has credit.

7. Run `bin/grip-mock-interview shelve` for the seed shelf.
   After three rehearsals, `bin/grip-mock-interview shelf` recombines old questions
   through the follow-up doors.
   To rehearse them, write their question texts to a file, one per line,
   and add them with `bin/grip-mock-interview merge <deck> --generated <file> --kind seed`,
   so they keep the shelf's rule that no brief evidence is needed.

## The prediction

Before the real meeting, register through `lib.hypothesis_engine.register`
with `CLAUDE_DIR` unset so the prediction lands on the live ledger.
Freeze exactly eight deck question ids as the prediction set
and show them first.

Use these registration fields.

- The claim is "at least 3 of the N rehearsed questions come up
  in substance in the real meeting".
- The metric is "rehearsed questions that came up".
- The prediction is ">= 3".
- The deadline is the day after the meeting.
- The measure plan is required, because no collector counts this metric:
  "Before the meeting, freeze the eight question ids. After it, the operator marks
  each one hit, miss or operator-introduced, and the hits are counted."

Afterwards, the operator marks each frozen question
hit, miss or operator-introduced.
A hit means the same demand came up,
even in other words.
Duplicates count once,
and operator-introduced topics never count.

Report the result as prediction coverage, self-reported,
never as interview performance.
The operator's own account outranks any record.

## Privacy

Sessions, tickets and the shelf live under the backup root
reported by `bin/grip-mock-interview where`, never in a repository.
Outside prompts pass the redaction shield,
and nothing from a rehearsal is committed.
The earned sigil is recorded in GRIP's passport under a digest of the session's name,
so no person or company named in a slug leaves the backup root.
