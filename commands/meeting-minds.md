---
description: "Hold a meeting of minds: GRIP's own records ground the question, an advisor sharpens it, four models from four vendors answer and test each other, a judge from another vendor picks the strongest, and the meeting is sealed."
argument-hint: "Question for the minds"
---

# /meeting-minds

`/meeting-minds` is ultrathink++, the planning council that `/connect` v2 builds on
(V>> 2026-12-11). It never rests on one answer: a meeting stands only when at least three
minds answer, and the judge shares a vendor with none of them.

## Run it

```bash
bin/grip-meeting-minds "<question>"
bin/grip-meeting-minds --context-file spec.md "<question>"   # every mind also reads the file
bin/grip-meeting-minds --json "<question>"                    # the whole meeting as JSON
```

Options: `--minds fable,astra,carbon,kimi` (seats from `lib/ultrathink_trio.LADDER`),
`--rounds 1|2` (default 2) and `--quorum N` (default 3). Grounding decides for itself what
travels with the question (see Privacy): `--no-ground` sends no record of GRIP's, and `--ground`
sends every record found. Exit 0 means judged and sealed, 2 means refused, 3 means sealed
with no judge's verdict, and 64 means a bad request.

Then synthesise from the brief it prints. The judge's pick comes first, then each mind's
position and where the minds disagree. Keep each claim attached to the mind that made it.

## What happens

| Step | What | Code |
|------|------|------|
| Ground | GRIP's own records that bear on the question, as path-and-title lines | `lib/ultrareason.py` `_default_ground` |
| Advise | One registry seat, Gemini 4 Argon first, sharpens the question | `sovereign_council.consult_advisor` |
| Debate | Fable 5.2, GPT-6 Astra, Gemini 4 Carbon and Kimi K3.1 Pro answer, then test each other | `lib/ultrathink_trio.py` `deliberate` |
| Quorum | At least 3 substantive answers, or the meeting is refused before the judge | `lib/meeting_minds.py` `require_quorum` |
| Judge | The first of xAI, Qwen, Gemini 4 Argon and DeepSeek whose company wrote no part of the debate, in either round, and that did not advise | `sovereign_council.judge` |
| Seal | The prompt, each mind's position and tests with the model that wrote each part, the debate record's seal, and the verdict | `sovereign_council.seal` |

The minds are seated by benchmark, as read on 2026-12-11. Terminal-Bench 2.1 puts Fable 5.2
at 65.8%, Gemini 4 Carbon at 64.5%, GPT-6.2 Astra at 62.1% and Kimi K3.1 Pro at 59.7%.
ARC-AGI-2 puts GPT-6.2 Astra first at 95.8%. Each mind falls down its own ladder when its
first model fails, and two minds never share a vendor.

Grounding and the advisor fail open: an outage is recorded and the meeting goes on. A judge
whose reply cannot be used (cut off, unparsed, or naming no mind) hands the verdict to the next
judge that qualifies.

## Check a meeting

```bash
grip-sovereign-council --verify <sha>
grip-sovereign-council --show <sha>
```

A clean seal proves that nobody changed the record. It does not prove that the minds were right.

## Cost

Fable runs on the subscription through HAL's wire, and Astra on the Codex subscription.
Gemini 4 Carbon (4 US dollars in and 20 out per million tokens) and Kimi K3.1 Pro highspeed are
metered, and so are the advisor and the judge. Two rounds make about 8 seat calls, plus one
advisor call and one judge call. A Kimi rung may wait up to 900 s, so a slow Kimi can hold a
round for up to 15 minutes for each rung it tries.

## Privacy

The question and the context file go to five or six companies: four minds, one advisor and one
judge. Never put secrets, personal data, client material or privileged material in a meeting.

GRIP decides by itself what of its own record travels with a question (V>> 2026-12-14). By
default it does three things:

- It shares the paths and titles of its own skills, rules and docs, and only those that are
  files on GRIP's main branch in plain text, which were reviewed before they landed.
- It keeps memory notes, HAL's notes and signed decision records on this machine, and any
  local, untracked or encrypted file in a shared folder, because their titles can name a
  person, a client or a private matter.
- It shares nothing when the redaction shield would hide anything in the question, and nothing
  when the shield cannot run or GRIP's main branch cannot be read.

The prompt carries only the records it shares. It never says how many records stayed on this
machine, so the minds cannot learn that private records exist. The meeting's local note and
its footer keep those counts by kind, and say why nothing was shared when nothing was.
`--no-ground` shares nothing, and `--ground` shares everything found, memory notes included.

## Related

- `/ultrathink`: the three-seat trio this reuses.
- `/connect`: the coding relay that `/meeting-minds` will plan for in v2.
- `rules/exogenous-anchor-law.md`: why the judge never shares a vendor with a mind.
