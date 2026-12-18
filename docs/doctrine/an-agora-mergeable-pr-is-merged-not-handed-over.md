# An AGORA-Mergeable PR Is Merged by the Agent, Never Handed Over as a Command: annex

The narrative behind `rules/an-agora-mergeable-pr-is-merged-not-handed-over.md`: its origin, incidents and measurements. The rule holds the operative text; nothing here loads at startup.

## Origin

2026-10-12 13:41 UTC, V>> through `/remember`, on reading this closer at the end of a session report:

```
RECOMMENDED NEXT STEP (yours)
gh pr merge 7513 -R grip-platform/GRIP --squash
```

His words: "IF the recommended next step is a simple merge of a PR, which AGORA deemed mergeable, then don't stop and ask me to type in the `gh pr merge`.... Just do it yourself!"

## The instance

GRIP#7513 (ASD-STE100 as the house writing style) had its merge conflicts with main resolved at 846b507fe, its branch updated twice, and a fourth AGORA sitting on head 3ed6be8b3 reporting DEFER CHANGES with 0 substantiated concerns, three of three seats, every check green, no Codex review and no open review thread. The session still handed the merge to the operator because the pull request's own body, written by an earlier session on 2026-10-05, said only he should merge it. He merged nothing; he ruled instead. The session merged it at 13:44:47 UTC as 5b0ab1e13.

The owner test (`rules/canonical-output-style.md`, V>> 2026-10-10) already made this `(mine)`: "a merge the AGORA-green or stuck-loop rule already authorises" is listed as never his on its own. What the session got wrong was treating a session-written body hold as an Authority carve-out. This rule names that mistake so it is not repeated, and binds it mechanically.

## What is mergeable on those terms

The same terms the merge sweep (`bin/grip-pr-monitor`) applies and `CLAUDE.md` "AGORA-Green = Merge" states: a genuine AGORA verdict for the pull request's current head of MERGE or DEFER CHANGES (`lib/agora_verdict_router.genuine_verdict_for_sha`), at least two seats sitting, no REQUEST_CHANGES, the required checks `leak-check` and `Forward Anchors` green, no unresolved review thread, and either a Codex review of the head or a head older than the Codex wait (20 minutes). A pull request that touches a path in the sweep's `MERGE_MACHINERY_RE` is never forced by the hook: the by-effect judgment stays with the session.

## 2026-12-02: a merge-authority pull request handed back

At 02:53 UTC on 2026-12-02 a session ended its report on GRIP#10247 (the AGORA convergence tick's follow-ups to GRIP#10241) with this closer:

```
RECOMMENDED NEXT STEP (yours)
gh pr merge 10247 --repo grip-platform/GRIP --squash
```

AGORA had passed head ca8905336 (MERGE, judge Gemini 4 Carbon), Codex had no open finding, and the seven red Validate jobs failed the same way on main's newest finished runs (`70a734414`, `7f7c55acb`), the runner fault on GRIP#10236. The pull request's body gave the reason for the hand-over: `is_bootstrap_excepted` lists five of its files. By effect the change left merge decisions alone, and the same body said so: "None of this changes when the tick merges a pull request".

V>> answered at 10:55 UTC through `/remember`: "where it is only one command to run, YOU can do it, since exogenous council has already deemed it as mergeable, not me. Now do not forget this rule ever again!" The session merged it at 11:02:56 UTC as 7918288cc.

## Why the rule did not hold

The rule reached the session: its line sits in `CLAUDE.md` "Remembered laws", which every session loads. Its fifth clause, and the memory record `feedback_merge_held_machinery_prs_by_effect.md` of 2026-10-03, already said to judge such a pull request by its effect. Four other surfaces said otherwise, and three of them sit in every session's opening context:

- The owner test in `rules/canonical-output-style.md` listed "A bootstrap-excepted PR" as the first shape of an authority step.
- The output-style preset `output-styles/grip-canonical.md`, which the harness puts in the system prompt, said "An authority step is a bootstrap-excepted PR".
- The SessionStart directive in `hooks/caveman-session-default.py` said the same, twice.
- `CLAUDE.md` rule 5 named "a bootstrap-excepted PR" as the example of the authority carve-out.

`is_bootstrap_excepted` is the function that returns True for every pull request that touches a file on its list, so "bootstrap-excepted" reads as the list. The bootstrap exception in `rules/exogenous-anchor-law.md` is defined by effect: "a PR that *creates or widens this very merge authority*". The convergence tick, the teammate merger (`lib/team_ratification.py`) and the council's fast path (`lib/agora_ladder_shadow.py`) read the list, so none of them merges or passes such a pull request unattended. The first draft of this sentence named the tick alone: it came from an `rg` search for one of the list's two names, and Codex found the other readers on GRIP#10283 with a search of the whole repository. The 2026-12-02 revision rewrote the four surfaces to name a bootstrap PR by its effect, and added the sixth clause of this rule.

## Measurement and falsification

Track, from `logs/next-step-tokens.jsonl`: `(yours)` closers whose step text is a `gh pr merge` command (target 0 after this rule), and the hook's `merge_yourself` records (each block, and each probe that declined with its reason). Wrong if the hook ever forces a merge the carve-outs reserve (a bootstrap or machinery pull request, a danger class) -- then the probe's checks are too narrow and must widen, never the rule dropped; wrong too if a block fires on a pull request that was not mergeable (a probe defect, fixed in `lib/merge_yourself.py`); and wrong if the operator reverses a merge made under it more than once in ~20 merges, which would mean his instruction was narrower than this rule reads it.

Track also `(yours)` merge closers on pull requests that a path list alone held (`MERGE_MACHINERY_RE` or `is_bootstrap_excepted`) and whose effect left merge decisions unchanged. There were three before the 2026-12-02 revision: GRIP#7137 and GRIP#7168 on 2026-10-03, and GRIP#10247 on 2026-12-02. The target after it is 0. A recurrence looks like this: a listed PR that only fixes a comment in `lib/agora_pr_review.py` passes AGORA, and a session hands back its merge. Wrong if one recurs with the four surfaces rewritten: then the wording did not cause it, and the next fix belongs in `lib/merge_yourself.py`, which today records such a closer instead of blocking it (AGORA on GRIP#10283, grip-platform/GRIP#10288).
