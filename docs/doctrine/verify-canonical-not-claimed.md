# Verify Canonical, Not Claimed: annex

The narrative behind `rules/verify-canonical-not-claimed.md`: its origin, incidents and measurements. The rule holds the operative text; nothing here loads at startup.

Origin: 2026-05-16. Three recurrences: (a) dispatch agent claimed `status: completed`
after 1/3 of the work; (b) Tasks #1842-1847 marked "completed" yet the canonical
tree contradicted every claim; (c) PR-merged treated as "done" in a dirty-tree env.

## The Rule

Origin: 2026-06-01 task-drift
  RCA (a live-3-weeks site framed as an open decision off a stale `pending`).

## Self-Describing Artefacts Are Claims, Not Evidence

An earlier draft of this
section claimed a self-report carries "zero independent information" — that
absolute is refuted by signatures, and it is also the clause that manufactures
`assert path.exists()` ceremony and, one council warned, pressure to delete
audit records.

**The originating instance.** `lib/unified_memory_brief.py::inject_into_memory`
enforced a line cap by keeping the head and discarding the tail — where every
append lands — destroying 109 pointers in a sandboxed run while returning
`True` and logging nothing (`git show dcaa01c48^:lib/unified_memory_brief.py`,
lines 642-649; the run is recorded in the fix, GRIP#4997, commit `dcaa01c48`).
The success return was the only signal, and it was uninformative by
construction. The same defect had a test-side twin:
`test_truncation_is_recorded_not_silent` read `lines_kept` out of the JSONL the
code under test had just written, and that field is passed the constant
`MEMORY_LINE_LIMIT` at the call site, so it cannot disagree with itself.

Measured instance, re-run 2026-10-03 on `_trim_to_line_limit`:
the on-disk test added for exactly this reason adds nothing against keeping one
line too many, which an older on-disk check already kills, yet it alone kills
keeping one line too few or half of them. That is a surplus kill under the
clause below: the value was real, and specific to the mutant.

Measured on GRIP's suite: a naive detector flags 202 of 1,458 test
files (13.9%), over the 10% false-positive ceiling; a tight one flags 4 and
misses the real pattern. `tests-must-be-able-to-fail.md` refused its own shim
on a different measurement (`Path.home()`, about 97% false positives); both
are GRIP's suite, not a universal finding.

Origin, 2026-08-20: five non-Anthropic councils weighed this as a candidate
PARAMOUNT doctrine. None of the four asked about promotion backed a standalone
rule (`34931d95780d2c52` was cut off before its verdict), and they split on
where to fold it: here (`963f752931678405`), or `prove-it-claims-canonical.md`
(`28ab5955789e09ca`, `b00b421998c03b13`). The fifth judged only the mechanism
and said `tests-must-be-able-to-fail.md` (`55ff18b91cafeac7`). The records sit
in gitignored `state/sovereign-council/` under the shared demo key, so they are
not attributable, and a reader with only this checkout cannot open them.
