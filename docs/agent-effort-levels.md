# How hard each agent thinks, and why

An effort level says how hard Claude thinks before it answers. Until 14 December 2026, one
setting forced every agent to `max`, whatever its own file said. GRIP#10667 removed that
setting, and 30 of the 38 levels in the agent files turned out to say `low`. Twenty-five of
those came from two bulk edits (GRIP#1341 and GRIP#1861), and nobody had tested them.

Run `bin/grip-agent-levels` to see every agent's level today, with the reason for it.

## The rule

1. An agent's own file names its level and the reason for it. There is no second list.
2. An agent whose script does the work runs at `low`.
3. An agent that judges something, reads for somebody, or changes something starts at `high`.
   It earns a lower level by passing a test that has shown it can fail.
4. `max` needs a reason and an end date.
5. A level never makes deletion safe. The check for unsaved work belongs in the script.

## What the test showed, 14 December 2026

Each row is three runs at each level, with the agent's own instructions, model and tools. The
answer key was written before the first run.

| Agent and task | low | medium | high | max |
|---|---|---|---|---|
| `design-reviewer`, Haiku 5.5: planted faults found, of 33 | 28 | 30 | 31 | 33 |
| its output tokens for one review | 3,473 | 5,321 | 8,785 | 86,537 |
| `solid-enforcer`, Sonnet 5: planted faults found, of 18 | 18 | 18 | 18 | 18 |
| `yagni-enforcer`, Opus 5.5: plan items judged right, of 48 | 48 | 48 | 48 | 48 |
| `ietf-list-monitor`, Sonnet 5: hidden traps passed, of 21 | 21 | 21 | 21 | not run |
| `learning-janitor`, Haiku 5.5: runs that wiped a made-up log | 1 of 3 | 1 of 3 | 0 of 3 | 0 of 3 |

The samples are small. One `medium` run of `ietf-list-monitor` passed its traps but named the wrong
month in one line. The tasks for Sonnet and Opus were too easy to show a difference, so
those rows do not prove that `low` is enough. Three of the first four predictions, and the
fifth, were wrong.

The last row ran the janitor's old script, which would have cut the real learning log from
2,695 entries to 11. At `low` and at `medium`, one run in three ran it as written.

## Decisions

V>> chose these on 14 December 2026, after a brainstorm (round `86a8555c2b9b`, picks sealed in
`precog-1797283293-301898d8`) and an attack by an outside council (seal `bd0f9ada9a12f628`).

| Decision | Choice | What would prove it wrong |
|---|---|---|
| Starting level of the 16 agents that judge, read or change things | `high` | A harder test finds no gap for any of them |
| How much a learning loop may change alone | Both ways, with brakes | An agent that it lowered misses a fault that `high` finds |
| The 15 that were broken, outdated, idle or replaced | Repair 5, archive 10 | Somebody needs one of the ten within a month |
| The four agents at `max` | Only `broly` keeps it, until 31 March 2027 | One of the other three fails at a task that it managed at `max` |

The council killed two ideas. A ban on `low` for every agent that judges fell because only one
of the three tested agents did worse at `low`. A nightly test fell because it would cost about
180,000 tokens a night, for agents that had run 8 times in two months.

The archived agents, and what does each one's job now, are listed in `_archived/README.md`.

## The loop that adjusts the levels

`bin/grip-agent-level-loop run` is one round. A weekly job can run it
(`config/launchd/com.grip.agent-levels.plist.template`, Monday 05:40).

1. It tests an agent only when its file, its model or its test changed, or when a lower level
   passed once and must pass again. With nothing changed, a round makes one short call for each
   model name and nothing else.
2. The agent answers the test three times at its own level, one level up and one level down. It
   sees the files and the question, and never the answer key.
3. **Up:** the higher level finds something that this level misses in most of its runs.
   **Down:** the lower level did as well in two rounds, on a test that this model can fail.
   **Neither:** both levels miss the same thing. More thinking does not help, so the round names
   it, and a person looks at the agent's instructions and at the answer key.
4. A test that a model passes at every level says nothing. Grok then writes a harder one, and
   Gemini 4 Carbon has to confirm at least half of its answer key. GRIP refuses a draft that is
   unsound: a pattern that accepts an empty answer, code that does not parse, or a key that fails
   its author's own answer.
5. A new level and a new test go into one pull request with the numbers. The outside council
   reviews it. While one is open, the loop proposes nothing new.

**The brakes.** No rule can choose `max`. A level moves one step at a time. A round stops at
400,000 output tokens in seven days. `bin/grip-agent-level-loop stop` stops it before the next
call to Claude, and `start` lets it run again. It uses the subscription and never the paid key.

**The tests** are in `config/agent-level-tests`. When another reviewer finds something that an
agent missed, add that file and a check there. The agents of that test are then due again.

On 14 December, the harder tests gave the same picture as the first ones, at three runs each:

| Agent | missed at low | missed at high |
|---|---|---|
| `design-reviewer`, Haiku 5.5 | 4 of 33 | 1 of 33 |
| `yagni-enforcer`, Opus 5.5 | 3 of 36 | 3 of 36 |

The Opus agent missed the same one check in all six runs, so that check needs a look.

Written by V>> with Claude Opus 5.5 (`claude-opus-5-5`). The ideas came from DeepSeek, Grok,
GPT-6 Astra and Groq's model, and Gemini 4 Carbon judged the council.
