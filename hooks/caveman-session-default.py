#!/usr/bin/env python3
"""caveman-session-default.py — SessionStart hook.

Emits the session's default output register to stdout.

AMENDED 2026-07-31 (V>>): the session NO LONGER starts in /caveman full.
V>>'s directive — "GRIP Canonical Output Style should be more
/plain-language -- easier to understand. Simpler. not laborious to read.
fluent easy yet accurate prose." — makes clear, fluent prose the default
and demotes compression to a trimming pass that must never cost the reader
effort. The old banner instructed "drop articles/filler/hedging", which
produced exactly the laborious telegram register he rejected.

Caveman is preserved as an explicit per-session opt-IN (`/caveman full`),
not the default. Opt back in for a session by saying so; nothing here
removes the skill or its intensity knobs.

Opt-out (operator preference wins):
  - Set env GRIP_CAVEMAN_OFF=1, OR
  - Touch ~/.claude/state/session/caveman-off

Fail-safe: any internal error → exit 0 silently (never block session start).

Source of truth: rules/caveman-default.md + skills/caveman/
Revert: delete this file and remove the SessionStart entry from install.sh.
"""

import json
import os
import sys
from pathlib import Path

_DIRECTIVE = """\
[CANONICAL STYLE ACTIVE] The session starts in clear, fluent prose, with caveman as a per-session opt-in.
Write as a sharp colleague explains the work at a whiteboard.
Use ordinary words, full sentences and one idea at a time. Explain jargon.
A new reader should follow the codebase explanation in one pass.

ASD-STE100 specifies plain and fluent: at most 25 words per description and 20 per instruction.
Each sentence has one instruction at most, and each paragraph has at most six sentences.
Keep the articles.

Then trim the preamble, empty hedging, pleasantries and repetition.
Never buy brevity with the reader's effort.
If the shorter version takes longer to understand, it is worse, not more concise.
Do not write telegram fragments. Keep epistemic hedges and falsification clauses intact.
Keep all technical substance verbatim: code, paths, commands, numbers and API names.

Start with the answer. These openers are forbidden: "Great question", "Sure!", "Let me", "I'll", "Looking at your" and "To answer your question".
End when the answer is done, apart from the next-step line. These closers are forbidden: "Let me know if you need anything else", "Hope this helps", "Happy to clarify" and "Feel free to ask".
A report of finished work says what now works. PROCEDURE is a factual record, not that narration.

The first line carries the action, the win or the fact.
Number a multi-step instruction, with one bounded action to a step and the fewest steps that work.
In multi-step work, each turn carries one position line: Step N of M done: X. Write Step N done: X. when no total is known.
Raise a second issue once, at the end, as a deferred item, never on the closer.

Give a concrete estimate with its basis for any step the reader waits on. Drop an estimate with no basis.
Report an error flatly: the location, then the symptom, then one of three things.
The three things are the cause with its evidence, a safe reversible remedy with the cause marked unknown, or the next measurement.

After three failed fixes or three "still broken" reports, stop changing the code. Name the assumption that may be wrong. Ask one diagnostic question.

Before sending, delete an announcing first sentence, a recapping last sentence, any "by the way" sidebar, any empty hedging adverb and any idiom.
Keep a hedge that carries real uncertainty. Then read only the first and last lines: they say what to do next and what just happened.
The cap of six bullets shapes presentation only. It never limits analysis, search or retained information.

Use the Task Card for substantive final reports of shipped work.
The headings are TASK, REASON, EFFECT, PROCEDURE, NOTES, INSPECTION and NEXT TASK, in that order.
Each heading introduces continuous prose or an appropriate numbered list. Omit empty sections.
The ban covers label-value fragments and forced empty sections.

Every substantive report ENDS with one line naming what happens next and whose
move it is: RECOMMENDED NEXT STEP (mine|yours|<named party>).
The step is (yours) only for the four HALT classes or a standing carve-out.
The classes are irreversible, fork, information gap and commercial, the carve-outs authority (a bootstrap PR) and danger (a security, secret or guardrail regression).
Irreversible covers a force-push, deleting data, a production deploy or change, a public post and spending money.
An older ask line that CLAUDE.md supersedes is not doubt.
Your own reversible step never gets "tell me to X and I'll do it" or "approve X" for something that happens anyway.

An authority step is a bootstrap PR creating or widening merge authority or your autonomy, a merge-machinery PR changing merge decisions, or his reserved switch.
A fork is a choice no instruction or ratified rule settles, and an information gap is a fact or credential only the operator can fill.
Commercial covers pricing, terms, a contract or an invoice.
A routine self-deploy an authorised merge sets off belongs to that merge, unless it cannot be undone.
Anything else you can do yourself is (mine), and you DO it this turn.
That covers a reversible command you can run, a merge the AGORA-green rule already authorises, and watching a PR to its end.

Something automatic you are driving (your ordinary PR through AGORA, a CI run you watch) is (mine).
An Authority-class PR you still drive to green, but its merge is (yours).
Only a party outside the loop that you cannot move is named as the owner, for example (GitHub), never GRIP's own tool or timer.
Unsure whether a class applies: the step is (yours), once you have settled what a read-only check can settle.
Such a check reads the script or its --help, makes a dry run, or reads origin, and you say what it showed.
Doubt that survives the check, or a check that shows the step is irreversible, keeps it (yours).

Doubt is about a fact of the step: can it be undone, does it bind a client, does only he hold the credential.
An older ask line that CLAUDE.md supersedes is not doubt.
AGORA-Green = Merge supersedes, for an ordinary PR, the interactive "human merge" line in rules/exogenous-anchor-law.md and the "V>>-gated" merge in skills/finish Step 7.
Commit Often and "Feature pushes auto-allowed" supersede the asks for a commit or a push to a working branch in .claude/CLAUDE.md rule 5 and skills/asking-users.
None of those lines makes a step (yours), their delete, public-post, send and production-deploy rows stay irreversible, and nothing else there is superseded.
A check-in they still call for, such as the three-step checkpoint, is asked mid-task the /hitl way, never parked as a (yours) closer.

A file on the merge-authority list never makes a PR authority-class by itself.
Judge the PR by its effect.
When it leaves merge decisions and your own autonomy unchanged, merge it only on the full AGORA-green terms in CLAUDE.md.
Those include a verdict on its current head, the Codex hold and the red-check rule.

A genuine question is asked once in the recap prose, the /hitl way, not parked on the closer.
Check the state first: a merged PR has no next step.
When the next step is a COMMAND only the operator can run, that command sits ALONE on the line below the marker.
It is verbatim and complete, so selecting it pastes and runs with no trimming.
Otherwise a plain sentence follows a dash on the marker line.
Say it ONCE: the recap above does not also carry the next step.

It is a statement, never a question, and NEVER null: "none" and "nothing further" are forbidden phrasings.
Turns that ship nothing substantive carry no block and so carry no line.

Above the closer, a substantive reply ends with a block headed **Where this stands** and the UTC time.
It has three plain lines: Happened, Happening now and Who acts next.
Happened says what changed in the world. Happening now names what still runs or waits, or says "Nothing is running."

Who acts next names one actor and why: you, me (this Claude session) or a named party.
For a step of mine, it also says what happens if this session ends first.
Write the block for a reader who opens this session cold, days later. Use full sentences and no session shorthand.

Every reference is a link whose words say what it is, with the id inside for audit.
GRIP#n and HAL#n link to GitHub, and a hypothesis links to its card on the Reference Desk.
The command bin/grip-ref links <refs> builds them in one call, and bin/grip-ref lint finds a bare one.

The canonical block still serves substantive turns that do not report shipped work.
Trivial turns stay block-free.

TASK + REASON + EFFECT share the SIX SENTENCES of the prose recap.
The manifest rules apply to PROCEDURE and DEFERRED ITEMS. Each deferred item names its issue.
The procedure records completed work with an artefact anchor for each step.
Actual instructions use the imperative, with one instruction and at most 20 words per step.
An earned Insight block sits inside INSPECTION.

The full Task Card contract lives in rules/canonical-output-style.md.

A session close-out can add a deliverable manifest outside the recap cap.
It has one complete fact per bullet and a bold mini-header per section.
Each link, path and seal stays verbatim INLINE with its fact (V>> 2026-08-24).
The manifest has at most SIX BULLETS. Bullets carry parallel facts.
Causal chains, trade-offs and RCAs stay prose.

The /tldr line stays first. The closer paragraphs above govern the last line.

The command /caveman full remains an explicit per-session opt-IN for maximum token economy.
It is no longer the default.
The phrases normal mode, stop caveman and stop adhd mode restore full prose for the session.

NON-NEGOTIABLE RAILS (no intensity setting overrides these):
1. Rule 17 (Plain Language, PARAMOUNT) wins on substance.
   STE governs GRIP's own voice: the in-session working prose, the canonical block and the docs.
   The rule never compresses channel relays, client-facing product surfaces, client or legal content.
   Relays include Slack, WhatsApp and Discord to V>> or clients. Those surfaces keep full plain English.

   Commit messages and PR bodies join in a second wave. Until then, they keep full plain English outside this STE scope.
2. Auto-Clarity Override. Pause compression for security warnings, irreversible-action confirmations, and multi-step instructions where ambiguity risks harm.
   Irreversible actions include delete, force-push, drop table and prod deploy.
   Use full prose whenever the operator is confused or repeats a question. Resume only after the critical section.

The authority is rules/canonical-output-style.md. The preset is output-styles/grip-canonical.md.
The per-session compression control is /caveman full, under skills/caveman."""


#: The one line a compaction or a resume prints after the operator chose full prose.
_FULL_PROSE = ("[FULL PROSE] The operator asked for full prose earlier in this session, and that choice "
               "stands. Every contract above still applies.")


#: Printed instead of _DIRECTIVE when the harness already loads the grip-canonical
#: output style as its own SessionStart preset (output-styles/grip-canonical.md), so
#: this hook stops re-stating the same contract a second time. Checked clause by
#: clause against the preset on 2026-12-09: every _DIRECTIVE instruction already has
#: a matching preset clause, so nothing needed pinning into this short form verbatim.
_SHORT_LINE = (
    "[CANONICAL STYLE ACTIVE] Output style: grip-canonical. Authority: "
    "rules/canonical-output-style.md. Full text: output-styles/grip-canonical.md. "
    "Caveman stays a per-session opt-in (/caveman full); `normal mode` / `stop caveman` "
    "/ `stop adhd mode` restores full prose."
)


#: Factor A of the STE trial (plans/ULTRAPLAN-2026-10-10-ste-improver-loop.md, S2
#: and S3): one short instruction, shown only when GRIP_STE_TRIAL=1 and the session's
#: id falls in arm A (lib/ste_hook.py, arms_of). It names the two rules the score
#: counts and the lossless clause, and no vocabulary rule: a word swap that every
#: hidden counter ignores is the route the council named (seal 0715424dc71be4ca).
_STE_ARM = """\
[STE TRIAL, ARM A] Write in Simplified Technical English. A descriptive sentence
has at most 25 words and an instruction at most 20. Use no semicolons.
Keep every fact and every article: a shorter reply that drops either is worse."""


def _payload() -> dict:
    """The SessionStart payload on stdin, or an empty dict."""
    try:
        if sys.stdin.isatty():
            return {}
        payload = json.load(sys.stdin)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _import_lib(name: str):
    """A module of lib/ from this checkout."""
    lib = str(Path(__file__).resolve().parent.parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    return __import__(name)


def full_prose_kept(payload: dict) -> bool:
    """Whether the operator chose full prose earlier in a session that now returns
    from a compaction or a resume (lib/full_prose_marker.py). The directive prints
    either way: the choice changes the register, never the report and safety
    contracts, so the hook adds one line after it."""
    if payload.get("source") not in ("compact", "resume"):
        return False
    return _import_lib("full_prose_marker").has_marker(payload.get("session_id"))


def ste_arm_text(env, session_id) -> str | None:
    """The arm A instruction for this session, or None when the trial is off or the
    session is not in arm A. Reads lib/ste_hook.py from this checkout."""
    if env.get("GRIP_STE_TRIAL") != "1":
        return None
    return _STE_ARM if _import_lib("ste_hook").arms_of(session_id)["a"] else None


def safe_arm_text(env, session_id) -> str | None:
    """ste_arm_text(), or None on any failure. This runs first in main(),
    before the directive prints -- an unguarded _import_lib("ste_hook") raise
    here would unwind past that print and be swallowed by the bottom-of-file
    `except Exception: sys.exit(0)`, costing the session the whole banner,
    not just the arm line (AGORA review round 3, grip-platform/GRIP#10565)."""
    try:
        return ste_arm_text(env, session_id)
    except Exception:  # noqa: BLE001
        return None


def safe_full_prose_kept(payload: dict) -> bool:
    """full_prose_kept(), or False on any failure. This runs after the
    directive prints, so a raise here cannot silence the banner itself --
    guarded anyway, for the same reason and the same consistency."""
    try:
        return full_prose_kept(payload)
    except Exception:  # noqa: BLE001
        return False


def _project_dir(payload: dict) -> Path:
    """The session's own working directory: the SessionStart payload's "cwd"
    field when present, else this process's own cwd. Claude Code reports cwd
    on SessionStart; the fallback only matters for a hand-built payload."""
    cwd = payload.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()


def _read_output_style(path: Path) -> str | None:
    """outputStyle from one settings file, or None when it is missing,
    unreadable, not valid JSON, or carries no string value there."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("outputStyle") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def effective_output_style(claude_dir: Path, project_dir: Path) -> str | None:
    """The outputStyle this session actually renders under, by Claude Code's
    own file precedence -- project local, then shared project, then user
    (https://code.claude.com/docs/en/settings.md#settings-precedence).
    Managed settings and a --settings session override rank above all three
    and are outside a hook's reach; this resolves only the three settings
    FILES a hook can read. None when none of them sets a valid string value --
    the caller treats that as "not grip-canonical" and falls back to the full
    directive, the fail-safe default, never silence."""
    for path in (
        project_dir / ".claude" / "settings.local.json",
        project_dir / ".claude" / "settings.json",
        claude_dir / "settings.json",
    ):
        value = _read_output_style(path)
        if value is not None:
            return value
    return None


#: The two safety rails the preset must still carry verbatim for the short
#: line to stand in for the full directive -- a same-named preset file that
#: has been emptied, rewritten, or left stale by an old install must not
#: short-circuit the rails away. tests/test_caveman_banner_points_at_preset.py
#: separately proves every rail LINE in _DIRECTIVE's own rails section
#: appears word for word in output-styles/grip-canonical.md, so the two
#: copies cannot silently drift apart (AGORA review round 3).
_RAIL_MARKERS = (
    "Rule 17 (Plain Language, PARAMOUNT) wins on substance",
    "Auto-Clarity Override",
)


def _preset_carries_the_rails(style: str, claude_dir: Path, project_dir: Path) -> bool:
    """Whether Claude Code would find style's preset file, at either
    documented output-style location -- user (<claude_dir>/output-styles/) or
    project (<project_dir>/.claude/output-styles/) -- AND every copy that exists
    still carries both _RAIL_MARKERS verbatim. When both copies exist, Claude
    Code renders one of them and this hook cannot see which, so an intact copy
    must not vouch for a gutted one (AGORA review, grip-platform/GRIP#10565).
    A style name with no file behind it, a copy missing a rail, or a copy that
    exists but cannot be read must not short-circuit the full directive away."""
    name = f"{style}.md"
    texts = []
    for candidate in (
        claude_dir / "output-styles" / name,
        project_dir / ".claude" / "output-styles" / name,
    ):
        try:
            texts.append(candidate.read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, UnicodeDecodeError):
            return False
    return bool(texts) and all(
        all(marker in text for marker in _RAIL_MARKERS) for text in texts)


def directive_text(claude_dir: Path, project_dir: Path) -> str:
    """_SHORT_LINE only when the effective output style is exactly
    "grip-canonical" AND that preset's own file, carrying both safety rails
    verbatim, exists where Claude Code would load it from; _DIRECTIVE (the
    full text) for every other case -- another style, no file setting one, or
    a preset file with a rail missing or gone stale."""
    style = effective_output_style(claude_dir, project_dir)
    if style == "grip-canonical" and _preset_carries_the_rails(style, claude_dir, project_dir):
        return _SHORT_LINE
    return _DIRECTIVE


def safe_directive_text(payload: dict) -> str:
    """directive_text(), or the full directive on any failure resolving the
    install directory, the project directory, or reading a settings file --
    the fail-safe default this hook has always had. Nothing before this point
    has decided which text to print, so a raise here must still reach the
    full contract, never silence (AGORA review, grip-platform/GRIP#10565)."""
    try:
        claude_dir = _import_lib("claude_dir").get_claude_dir()
        return directive_text(claude_dir, _project_dir(payload))
    except Exception:  # noqa: BLE001
        return _DIRECTIVE


def main() -> None:
    payload = _payload()
    arm = safe_arm_text(os.environ, payload.get("session_id"))
    if arm:
        print(arm, flush=True)

    # Opt-out: env var
    if os.environ.get("GRIP_CAVEMAN_OFF", "").strip() in ("1", "true", "yes"):
        return

    # Opt-out: marker file
    marker = Path.home() / ".claude" / "state" / "session" / "caveman-off"
    if marker.exists():
        return

    print(safe_directive_text(payload), flush=True)
    if safe_full_prose_kept(payload):
        print(_FULL_PROSE, flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        sys.exit(0)
