#!/usr/bin/env python3
"""
Unified Memory Brief - Combines instance JSON, KONO, and lineage into
a single injection at session start.

Replaces separate inject_instance_next_up + recall_project_memories flows.

Usage:
    python3 unified-memory-brief.py [--inject-memory] [--skip-if-no-instance] <project_path>

Output: Structured markdown wrapped in <unified-memory-brief> tags.
When --inject-memory is passed, also writes a compact brief into
the project's memory/MEMORY.md for persistent context injection.
Exit 0 on success; exit 1 on no instance found (default), and when
--inject-memory could not update MEMORY.md. With
--skip-if-no-instance, a missing instance is a clean no-op (exit 0)
instead — for best-effort callers (e.g. grip_save) where a project that
is not yet GRIP-initialised is an expected, non-failure condition.
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# Path-portability shim (rules/path-portability.md): CLAUDE_DIR resolves to
# $CLAUDE_DIR env (when set) or $HOME/.claude.
_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from claude_dir import get_claude_dir  # noqa: E402

# Imported from _LIB, which is inserted again (idempotently) below, so a
# checkout always partitions with its own copy rather than the shared tree's
# (rules/shared-tree-is-not-canonical.md; GRIP#9857 pass 4 — the insert below
# used to be CLAUDE_DIR's, which this comment named before the fix).
# Deliberately not guarded by try/except: a memory writer that has silently
# lost its pin-protection must fail loudly, not quietly resume evicting
# binding records.
from binding_memory import partition_pinned  # noqa: E402

CLAUDE_DIR = get_claude_dir()
PROJECTS_DIR = CLAUDE_DIR / "projects"

if str(_LIB) not in sys.path:  # own lib (GRIP#9857), not CLAUDE_DIR's
    sys.path.insert(0, str(_LIB))
from path_encoding import encode_project_path  # noqa: E402
from memory_index_archive import (  # noqa: E402
    ARCHIVES_POINTER,
    Entry,
    IndexCannotFit,
    Limits,
    archive,
    entries_to_move,
    links_to_archives,
    pointer_target,
    without,
)
from memory_lock import LockTimeoutError, locked_read_modify_write  # noqa: E402
import next_step_block  # noqa: E402


def _emit_no_instance(reason: str, *, quiet: bool = False, **details: Any) -> None:
    """CBC funnel for every None-return out of load_latest_instance.

    Issue #3201: every failure path through ``load_latest_instance`` previously
    returned a bare ``None`` with no diagnostic, which surfaced through the
    ``grip_save.py::_run`` wrapper as ``[ ] Memory brief: `` — a checkbox with
    empty text, looking like a swallowed error. Same anti-pattern shape as the
    hyphen-refactor silent-skip fixed in PR #2706.

    This helper is the structural choke point: adding a new ``return None``
    branch to ``load_latest_instance`` without a reason argument is a syntax
    error, and the helper unconditionally writes the structured diagnostic to
    stderr unless the caller opts into ``quiet=True`` (used by background
    recall paths where missing instance is a legitimate expected outcome,
    e.g. ``grip_recall.py``).

    The CLI ``main()`` invocation (issue #3201's reproduction surface) keeps
    the default ``quiet=False`` so the operator always sees the reason.
    """
    if not quiet:
        parts = [f"[memory-brief] no instance ({reason})"]
        for key, value in details.items():
            parts.append(f"{key}={value!r}")
        # ASCII `|` separator (not `·` U+00B7) — terminal-encoding-agnostic.
        # AGORA #3207 round 2 Speaker C concern B mitigation: removes the
        # cp1252/legacy-encoding edge case where a non-ASCII separator could
        # raise UnicodeEncodeError on print. Anchored by test_emit_no_instance
        # _uses_ascii_separator in tests/test_unified_memory_brief.py.
        print(" | ".join(parts), file=sys.stderr)
    return None


def load_latest_instance(
    project_path: str, *, quiet: bool = False
) -> Optional[Dict[str, Any]]:
    """Load the latest instance JSON for a project.

    Returns the parsed instance dict on success, or ``None`` on any failure
    (missing index, corrupt JSON, empty instances list, missing instance_id,
    missing per-instance file, corrupt per-instance file). Every None-return
    path emits a structured diagnostic to stderr via :func:`_emit_no_instance`
    unless ``quiet=True`` (callers that legitimately tolerate missing
    instances — e.g. background recall on new projects — opt into silence).
    """
    encoded = encode_project_path(project_path)
    grip_dir = PROJECTS_DIR / encoded / "grip"
    index_file = grip_dir / "index.json"

    if not index_file.exists():
        return _emit_no_instance(
            "index.json missing", quiet=quiet,
            project=project_path, encoded=encoded, index_file=str(index_file),
        )

    try:
        index = json.loads(index_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        # AGORA #3207 Speaker C: UnicodeDecodeError is a ValueError subclass,
        # NOT an OSError subclass, so the prior (JSONDecodeError, OSError) tuple
        # let invalid-encoding index files reach an uncaught traceback. Listing
        # it explicitly closes the structural gap; cause field carries the
        # exception MESSAGE (not just class) so the operator sees the line/col
        # or invalid-byte detail without re-running.
        return _emit_no_instance(
            "index.json unreadable", quiet=quiet,
            project=project_path, index_file=str(index_file),
            cause=f"{type(e).__name__}: {e}",
        )

    instances = index.get("instances", [])
    if not instances:
        return _emit_no_instance(
            "index.json has empty instances", quiet=quiet,
            project=project_path, index_file=str(index_file),
        )

    # #3210: when EVERY entry lacks a usable serialized_at there is no
    # chronological signal — the prior max() then returned an insertion-order-
    # arbitrary entry and masked the data-quality problem downstream as
    # "latest entry has no instance_id". Surface it as a distinct, actionable
    # diagnostic. A single timestampless instance is unambiguous (it IS the only
    # candidate), so only >=2 all-empty entries trip this.
    dict_instances = [i for i in instances if isinstance(i, dict)]
    if len(dict_instances) > 1 and not any(
        i.get("serialized_at") for i in dict_instances
    ):
        return _emit_no_instance(
            "all instance timestamps are empty — cannot pick latest", quiet=quiet,
            project=project_path, index_file=str(index_file),
            instance_count=len(instances),
        )

    # D2 contract (council §3.3): max(serialized_at), not positional-last —
    # same bug #2910 fixed in kono_preload; concurrent/retried saves append out
    # of wall-clock order so instances[-1] != newest. DRY (#3210): route through
    # next_step_block.select_latest_instance — the ONE D2-correct selector —
    # which also filters non-dict entries (the hand-rolled max() would
    # AttributeError on a stray non-dict element).
    latest = next_step_block.select_latest_instance(instances)
    if latest is None:
        return _emit_no_instance(
            "no valid instance entry in index", quiet=quiet,
            project=project_path, index_file=str(index_file),
        )
    latest_id = latest.get("instance_id")
    if not latest_id:
        return _emit_no_instance(
            "latest entry has no instance_id", quiet=quiet,
            project=project_path,
        )

    inst_file = grip_dir / f"{latest_id}.json"
    if not inst_file.exists():
        return _emit_no_instance(
            "per-instance file missing", quiet=quiet,
            project=project_path, instance_id=latest_id, inst_file=str(inst_file),
        )

    try:
        return json.loads(inst_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        # Same CBC-closure as the index.json branch above (AGORA #3207 Speaker C).
        return _emit_no_instance(
            "per-instance file unreadable", quiet=quiet,
            project=project_path, instance_id=latest_id, inst_file=str(inst_file),
            cause=f"{type(e).__name__}: {e}",
        )


def validate_achievement(text: str) -> str:
    """Reject achievements that are clearly corrupted transcript fragments."""
    if not text:
        return "Session checkpoint"

    # Reject if contains markdown table fragments
    if '|' in text and text.count('|') > 1:
        return "Session checkpoint"

    # Reject if contains JSON/code artifacts
    if any(frag in text for frag in ['{}', '[]', '",', "',", '))', '`,']):
        return "Session checkpoint"

    # Reject if contains path fragments (transcript leakage)
    if '/Users/' in text or '~/.claude/' in text:
        return "Session checkpoint"

    # Reject if too short after prefix (e.g., just "feat: -")
    prefix_match = re.match(r'^(feat|fix|chore|refactor|docs|test|perf|style):\s*', text)
    if prefix_match and len(text) - len(prefix_match.group(0)) < 3:
        return "Session checkpoint"

    return text.strip()


def extract_achievement_timeline(
    instance: Dict[str, Any], max_achievements: int = 12
) -> List[Dict[str, Any]]:
    """Extract achievement timeline from lineage, newest first."""
    lineage_info = instance.get("lineage", {})
    lineage_chain = lineage_info.get("lineage", [])

    # Boilerplate that records that a session happened, not what it did.
    #
    # "Auto-checkpoint at N% context" is by far the dominant case and was missing
    # here: measured 2026-07-31 across the live lineage, 6,745 of 6,973 entries
    # (96.7%) were auto-checkpoints and only 209 recorded real work. Because the
    # timeline is truncated to a handful of rows before a new session reads it,
    # leaving this unfiltered meant telemetry crowded genuine achievements out of
    # the window entirely — the inherited summary described the act of saving
    # rather than anything that was accomplished.
    skip_phrases = [
        "Session checkpoint", "Continued the lineage",
        "Auto-serialized at session end", "Session ended",
    ]

    # Boilerplate carrying a VARIABLE suffix, so it must be matched as a
    # substring — the skip_phrases list above compares for exact equality and
    # therefore cannot catch these.
    #
    # "Auto-checkpoint at N% context" is the dominant case and was going
    # unfiltered: measured 2026-07-31 across the live lineage, 6,745 of 6,973
    # entries (96.7%) were auto-checkpoints and only 209 recorded real work.
    # Because the timeline is truncated to a handful of rows before a new session
    # reads it, that noise crowded genuine achievements out of the window
    # entirely — the inherited summary described the act of saving rather than
    # anything accomplished.
    prefilter_phrases = ("Session checkpoint", "Auto-checkpoint")

    seen_texts = set()
    achievements = []
    for entry in reversed(lineage_chain):
        achievement = entry.get("achievement", "")
        if not achievement:
            continue

        # Pre-filter obvious skips (before cleaning), substring-matched
        if any(p in achievement for p in prefilter_phrases):
            continue

        gen = entry.get("generation", 0)

        # Clean: take first line only (handle both real and escaped newlines)
        achievement = achievement.split("\n")[0].strip()
        if "\\n" in achievement:
            achievement = achievement.split("\\n")[0].strip()
        # Strip pipe chars that break markdown tables
        achievement = achievement.replace("|", "-")
        # Remove trailing date artifacts (e.g. " - 2026-02-09")
        achievement = re.sub(r'\s*-\s*\d{4}-\d{2}-\d{2}\s*$', '', achievement)
        # Strip trailing quotes/artifacts
        achievement = achievement.rstrip('"').rstrip("'").strip()

        # Validate: reject corrupted transcript fragments (defense in depth)
        achievement = validate_achievement(achievement)

        # Post-clean filter
        if any(phrase == achievement for phrase in skip_phrases):
            continue
        if not achievement:
            continue

        # Truncate to 120 chars
        if len(achievement) > 120:
            achievement = achievement[:117] + "..."

        # Skip duplicate achievement texts across generations
        if achievement.lower() in seen_texts:
            continue
        seen_texts.add(achievement.lower())

        achievements.append({"gen": gen, "achievement": achievement})

        if len(achievements) >= max_achievements:
            break

    return achievements


#: Truncation REASONS returned by :func:`recall_permanent_memories_page`.
#: The strings are part of the public contract: ``grip_recall`` renders
#: them differently, so a renderer must be able to tell a CONFIRMED extra
#: row ("8+ memories") from a saturated raw fetch that leaves the
#: existence of more rows unproven ("8 memories (possibly more)").
TRUNC_CONFIRMED_MORE = "confirmed_more"
TRUNC_PAGE_FULL_UNVERIFIED = "page_full_unverified"


def recall_permanent_memories(
    project_path: str,
    limit: int = 8,
    achievement_keywords: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Recall KONO memories for the project, preferring permanent ones.

    Returns a PAGE of at most ``limit`` memories. Callers that show the
    operator a number must use :func:`recall_permanent_memories_page`
    instead and say whether the page saturated -- ``len()`` of this result
    is a page size, and printing it as a total is how ``/recall`` came to
    report "8 memories" against 379 matches (2026-08-25).
    """
    memories, _ = recall_permanent_memories_page(
        project_path, limit=limit, achievement_keywords=achievement_keywords
    )
    return memories


def recall_permanent_memories_page(
    project_path: str,
    limit: int = 8,
    achievement_keywords: Optional[List[str]] = None,
) -> "tuple[List[Dict[str, Any]], Optional[str]]":
    """``(page, reason)`` -- the memories, and WHY more may exist.

    ``reason`` is ``None`` (complete), ``TRUNC_CONFIRMED_MORE`` (a further
    unique row was actually seen beyond the page), or
    ``TRUNC_PAGE_FULL_UNVERIFIED`` (the raw fetch saturated, so more
    cannot be ruled out, but no extra row was confirmed). The distinction
    is the contract: a bare "+" is an over-claim unless a row was seen,
    so the two cases must render differently. (AGORA council, PR #5079.)

    The reason is computed where the truth is already known: the
    substrate is asked for ``limit * 2`` and deduplicated, so a
    post-dedup count above ``limit`` means the page does not show
    everything this query found. That costs nothing.

    Reporting the real total would mean an unbounded recall, measured on
    2026-08-25 at ~1100 ms against ~155 ms for the page -- roughly seven
    times the cost, on a surface that runs every session. The honest cheap
    answer is to stop claiming the page is the total, not to buy the total.

    Uses achievement keywords for diverse recall instead of generic project name.
    """
    try:
        from kono_substrate import MemorySubstrate

        substrate = MemorySubstrate()

        # Build a richer query from recent achievements for diversity
        project_name = Path(project_path).name
        if achievement_keywords:
            query = "{} {}".format(project_name, " ".join(achievement_keywords[:6]))
        else:
            query = project_name

        requested = limit * 2
        results = substrate.recall(
            query=query,
            limit=requested,
            min_fitness=0.3,
            expand_spatial=False,
            project_path=project_path,
        )
        substrate.close()

        if not results:
            return [], None

        # Saturation of the RAW fetch, taken before dedup collapses it. If
        # the substrate returned everything we asked for, there may be more
        # beyond the window regardless of what dedup leaves behind.
        raw_saturated = len(results) >= requested

        # Sort: permanent first, then by fitness descending
        results.sort(
            key=lambda r: (r.get("is_permanent", False), r.get("fitness", 0)),
            reverse=True,
        )

        # Deduplicate by content prefix (prevents N identical results)
        seen_content = set()
        unique_results = []
        for r in results:
            key = r.get("content", "")[:80].strip().lower()
            if key in seen_content:
                continue
            seen_content.add(key)
            unique_results.append(r)
        results = unique_results

        # The truncation REASON, not a bare flag. A further unique row
        # confirmed beyond the page is `confirmed_more`; a saturated raw
        # fetch without a confirmed extra row is `page_full_unverified`.
        #
        # The second half matters because dedup runs in between: 16 rows
        # that collapse to exactly 8 unique would otherwise report
        # "complete" and render a bare "8 memories" -- the original defect,
        # reachable again through the duplicate-heavy path. Flagged by the
        # AGORA council on PR #5079 and reproduced before fixing.
        if len(results) > limit:
            reason = TRUNC_CONFIRMED_MORE
        elif raw_saturated:
            reason = TRUNC_PAGE_FULL_UNVERIFIED
        else:
            reason = None

        memories = []
        for r in results[:limit]:
            content = r.get("content", "")
            if len(content) > 200:
                content = content[:197] + "..."
            memories.append({
                "content": content,
                "fitness": r.get("fitness", 0),
                "is_permanent": r.get("is_permanent", False),
                "dimension_name": r.get("dimension_name", "unknown"),
            })

        return memories, reason

    except ImportError:
        return [], None
    except Exception:
        return [], None


def recall_strategy_transfers(
    project_path: str,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """Recall permanent KONO memories from OTHER projects (strategy transfer).

    Permanent memories are cross-validated 3+ times and represent proven
    strategies worth transferring across projects. Project-specific session
    state stays compartmentalized; only validated patterns transfer.
    """
    try:
        from kono_substrate import MemorySubstrate

        substrate = MemorySubstrate()
        # Recall permanent memories across ALL projects
        results = substrate.recall(
            query="strategy pattern workflow",
            limit=limit * 3,
            min_fitness=0.5,
            expand_spatial=False,
        )

        # Filter to permanent only, exclude current project
        current_project = str(project_path).rstrip("/")
        transfers = []
        seen_content = set()
        for r in results:
            if not r.get("is_permanent", False):
                continue
            mem_project = r.get("project_path", "")
            if mem_project.rstrip("/") == current_project:
                continue
            key = r.get("content", "")[:80].strip().lower()
            if key in seen_content:
                continue
            seen_content.add(key)
            content = r.get("content", "")
            if len(content) > 150:
                content = content[:147] + "..."
            transfers.append({
                "content": content,
                "source_project": Path(mem_project).name if mem_project else "global",
            })
            if len(transfers) >= limit:
                break

        return transfers

    except (ImportError, Exception):
        return []


def deduplicate(
    achievements: List[Dict[str, Any]],
    kono_memories: List[Dict[str, Any]],
    overlap_threshold: int = 3,
) -> List[Dict[str, Any]]:
    """Remove KONO memories that overlap significantly with achievements."""
    if not achievements or not kono_memories:
        return kono_memories

    # Build keyword set from all achievements
    achievement_keywords = set()
    for a in achievements:
        words = a["achievement"].lower().split()
        significant = {w for w in words if len(w) > 4}
        achievement_keywords.update(significant)

    filtered = []
    for mem in kono_memories:
        content_words = set(mem["content"].lower().split())
        significant_content = {w for w in content_words if len(w) > 4}
        overlap = len(significant_content & achievement_keywords)
        if overlap < overlap_threshold:
            filtered.append(mem)

    return filtered


def _fmt_achievement_timeline(achievements: List[Dict[str, Any]]) -> List[str]:
    """Section 1: Achievement Timeline (top 5). [] when there are no achievements."""
    if not achievements:
        return []
    out = [
        "## Achievement Timeline (Last {})".format(min(len(achievements), 5)),
        "",
        "| Gen | Achievement |",
        "|-----|-------------|",
    ]
    for a in achievements[:5]:  # Limit to top 5
        out.append("| {} | {} |".format(a["gen"], a["achievement"]))
    out.append("")
    return out


def _fmt_active_state(instance: Dict[str, Any]) -> List[str]:
    """Section 2: Active State (from next_up). [] unless completed/remaining/blockers."""
    next_up = instance.get("next_up")
    if not (next_up and isinstance(next_up, dict)):
        return []
    completed = next_up.get("completed", [])
    remaining = next_up.get("remaining", [])
    blockers = next_up.get("blockers", [])
    notes = next_up.get("notes", "")
    if not (completed or remaining or blockers):
        return []
    out = ["## Active State", ""]
    if completed:
        out.append("**Completed**: " + "; ".join(completed[:5]))
    if remaining:
        out.append("**Remaining**: " + "; ".join(remaining[:5]))
    if blockers:
        out.append("**Blockers**: " + "; ".join(blockers[:3]))
    if notes and isinstance(notes, str) and len(notes) < 200:
        out.append("**Notes**: " + notes)
    out.append("")
    return out


def _fmt_kono_memories(kono_memories: List[Dict[str, Any]]) -> List[str]:
    """Section 3: Key Memories (KONO). [] when none."""
    if not kono_memories:
        return []
    out = ["## Key Memories (KONO)", ""]
    for mem in kono_memories:
        perm_tag = "PERMANENT, " if mem["is_permanent"] else ""
        fitness_str = "{:.2f}".format(mem["fitness"])
        out.append("- [{}{}] {}".format(perm_tag, fitness_str, mem["content"]))
    out.append("")
    return out


def _focus_keywords(achievements: List[Dict[str, Any]]) -> str:
    """Recent-focus keyword string from the last few achievements ('general' if none)."""
    focus_keywords: List[str] = []
    for a in achievements[:3]:
        # Take first few meaningful words from each
        words = [
            w for w in a["achievement"].split()
            if len(w) > 3 and w.lower() not in ("feat:", "fix:", "chore:", "docs:", "the", "for", "with", "from")
        ]
        focus_keywords.extend(words[:3])
    return ", ".join(focus_keywords[:6]) if focus_keywords else "general"


def _fmt_session_context(
    instance: Dict[str, Any], achievements: List[Dict[str, Any]]
) -> List[str]:
    """Section 4: Session Context (generation / branch / focus). Always present."""
    lineage_info = instance.get("lineage", {})
    gen = lineage_info.get("lineage_depth", 0)
    branch = lineage_info.get("branch", "main")
    focus_str = _focus_keywords(achievements)
    return [
        "## Session Context",
        "",
        "Generation: {} | Branch: {} | Focus: {}".format(gen, branch, focus_str),
        "",
    ]


def format_brief(
    instance: Dict[str, Any],
    achievements: List[Dict[str, Any]],
    kono_memories: List[Dict[str, Any]],
) -> str:
    """Format the unified memory brief as structured markdown.

    Coordinator (#3209, CC 20 -> ~1): orchestrate per-section formatters, each
    of which returns its lines (or [] when its section is absent). Output is
    byte-for-byte identical to the prior monolith — sections append in the same
    order, with the same trailing blank lines.
    """
    lines = ["<unified-memory-brief>", ""]
    lines += _fmt_achievement_timeline(achievements)
    lines += _fmt_active_state(instance)
    lines += _fmt_kono_memories(kono_memories)
    lines += _fmt_session_context(instance, achievements)
    lines.append("</unified-memory-brief>")
    return "\n".join(lines)


BRIEF_START_MARKER = "<!-- GRIP-BRIEF-START -->"
BRIEF_END_MARKER = "<!-- GRIP-BRIEF-END -->"
MEMORY_LINE_LIMIT = 195  # 5-line safety margin from 200-line platform truncation

# The OTHER cap, and the one that actually fires. The harness loads 25,000 characters
# of MEMORY.md; 24_000 leaves roughly the same proportional margin the line limit takes.
# It counts characters, not bytes, although its warning says "24.4KB": Claude Code 2.1.336
# compares `trimmed.length` with 25000 (read in its own script on 2026-12-04, GRIP#10413).
# So an index full of dashes and accents needs no margin of its own. Kept as a literal rather than
# imported for the reason lib/auto_memory_writer.py records at its own copy: that
# module and lib/grip_doctor.py use incompatible sys.path conventions, and a
# duplicated literal that works beats an import that silently disables the check.
MEMORY_CHAR_LIMIT = 24_000


def _predecessor_generation(
    current_gen: int, achievements: List[Dict[str, Any]]
) -> Optional[int]:
    """Nearest distinct predecessor generation from the displayed lineage.

    Derived from the achievement timeline (the same chain rendered in the
    table directly above the context line), NOT arithmetic ``current_gen - 1``:
    ``extract_achievement_timeline`` dedups achievements by text and skips
    checkpoint phrases, so ``current_gen - 1`` may name a generation absent
    from the chain. Returns the newest distinct generation strictly older than
    ``current_gen`` (always a real chain member), or ``None`` when no such
    predecessor exists (first/single-generation session) — preserving the
    plain single-``Gen`` line for back-compat.
    """
    older = {
        a["gen"]
        for a in achievements
        if isinstance(a.get("gen"), int) and a["gen"] < current_gen
    }
    return max(older) if older else None


def format_compact_brief(
    instance: Dict[str, Any],
    achievements: List[Dict[str, Any]],
) -> str:
    """Format a compact brief for MEMORY.md injection (~16-20 lines)."""
    lines = [BRIEF_START_MARKER, "# Session Lineage", ""]

    # Achievement table (top 8)
    if achievements:
        top = achievements[:8]
        lines.append("| Gen | Achievement |")
        lines.append("|-----|-------------|")
        for a in top:
            lines.append("| {} | {} |".format(a["gen"], a["achievement"]))
        lines.append("")

    # Active state (remaining + blockers only)
    next_up = instance.get("next_up")
    if next_up and isinstance(next_up, dict):
        remaining = next_up.get("remaining", [])
        blockers = next_up.get("blockers", [])
        if remaining:
            lines.append("**Remaining**: " + "; ".join(remaining[:5]))
        if blockers:
            lines.append("**Blockers**: " + "; ".join(blockers[:3]))
        if remaining or blockers:
            lines.append("")

    # One-line context with generation bridge (memory-chain predecessor pointer,
    # mirroring the IDR hash-chain: each generation links to the one it came from)
    lineage_info = instance.get("lineage", {})
    gen = lineage_info.get("lineage_depth", 0)
    branch = lineage_info.get("branch", "main")
    pred = _predecessor_generation(gen, achievements)
    if pred is not None:
        lines.append("Gen {} <- Gen {} | Branch: {}".format(gen, pred, branch))
    else:
        lines.append("Gen {} | Branch: {}".format(gen, branch))

    lines.append(BRIEF_END_MARKER)
    return "\n".join(lines)


def strip_brief_section(content: str) -> str:
    """Remove existing GRIP brief section (between markers) from content."""
    start_idx = content.find(BRIEF_START_MARKER)
    end_idx = content.find(BRIEF_END_MARKER)
    if start_idx == -1 or end_idx == -1:
        return content

    end_idx += len(BRIEF_END_MARKER)
    # Also strip trailing newlines after the end marker
    while end_idx < len(content) and content[end_idx] == "\n":
        end_idx += 1

    return content[:start_idx] + content[end_idx:]


def truncation_log() -> Path:
    """Where a trim is logged: in the CLAUDE_DIR of this moment.

    A path that was fixed at import is the wrong one for a process that moves CLAUDE_DIR
    later. A test run does that, so its trims were logged in this machine's real log.
    """
    return get_claude_dir() / "logs" / "memory-truncation.jsonl"


def _warn(message: str) -> None:
    """Print one line to stderr; a stream that is closed or gone must not fail the write.

    OSError covers a broken pipe. ValueError covers a stream that is already closed
    ("I/O operation on closed file"), which is not an OSError.
    """
    try:
        print(f"[memory] {message}", file=sys.stderr)
    except (OSError, ValueError):
        pass


def _index_name(memory_file: Path) -> str:
    """Name an index with its project. Every index is called MEMORY.md, so the file
    name alone made each message read the same."""
    return f"{memory_file.parent.parent.name}/{memory_file.name}"


def _trim_message(memory_file: Path, note: Dict[str, Any]) -> str:
    """What the size limits did to an index, in one sentence for a person."""
    name = _index_name(memory_file)
    if "reason" in note:
        return (f"WARNING: {name} is over its size limit and keeps every line, because {note['reason']}. "
                "A session loads only the first part of it.")
    moved = []
    records = sum(len(found) for found in note["moved_to"].values())
    if records:
        moved.append(f"{records} pointer(s)")
    if note["other_lines_moved"]:
        moved.append(f"{note['other_lines_moved']} line(s) that are not pointers")
    return f"{name} was full, so {' and '.join(moved)} moved to {', '.join(note['moved_to'])}"


def _log_trim(memory_file: Path, note: Dict[str, Any]) -> None:
    """Say on stderr, and in the truncation log, what the size limits did to an index.

    Called only after the index was written, so an entry never describes a move that
    did not reach the disk. ``note`` names the records that left and the archive
    file each is in now, or the reason why nothing could leave.

    The log append fails open, and the message is printed outside its guard: a log
    that cannot be written is exactly when the message matters. Nothing hides a
    repeated message, because a trim that happens often is worth seeing.
    """
    record = {
        "event": "memory_index_not_trimmed" if "reason" in note else "memory_index_trimmed",
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "file": str(memory_file),
        **note,
    }
    try:
        log = truncation_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except (OSError, ValueError, TypeError):
        pass
    _warn(_trim_message(memory_file, note))


def _index_lines(brief: str, content: str) -> List[str]:
    """The lines of an index: the brief, one blank line and the content."""
    return f"{brief.rstrip()}\n\n{content}".split("\n")


def _index_text(lines: List[str]) -> str:
    return "\n".join(lines) + "\n"


def _lines_that_stay(lines: List[str]) -> Set[int]:
    """Where the brief block and the pinned block stand. Neither ever leaves the index.

    The pinned block is the one protection a record has that does not depend on its
    age (rules/binding-memory-records.md): a lesson written after an irreversible
    harm is old by the time it matters. The blank line below the brief stays with it,
    because every run puts it back.
    """
    pinned, _, at = partition_pinned(lines)
    stays = set(range(at, at + len(pinned)))
    if BRIEF_START_MARKER in lines and BRIEF_END_MARKER in lines:
        stays.update(range(lines.index(BRIEF_START_MARKER), lines.index(BRIEF_END_MARKER) + 2))
    return stays


def _entries_over_limit(lines: List[str], memory_dir: Path) -> List[Entry]:
    """What has to leave ``lines`` for the index to fit, or IndexCannotFit.

    Both limits count. The harness loads at most 200 lines and about 24.4 KiB of
    characters, and the two are unrelated: on 2026-09-19 the live index was 150 lines
    and 29,804 characters, and its last 20 pointers reached no session.
    """
    limits = Limits(lines=MEMORY_LINE_LIMIT, chars=MEMORY_CHAR_LIMIT)
    return entries_to_move(lines, _lines_that_stay(lines), memory_dir, limits)


def _fit_to_limits(brief: str, content: str, memory_dir: Path) -> Tuple[str, Dict[str, Any]]:
    """The index to write, and a note for the log when its size limits changed it.

    The lines that have no room are in an archive file before this returns, so a
    crash leaves a duplicate and never a loss (lib/memory_index_archive.py). When
    they cannot be archived, the index keeps every line and the note says why.
    """
    whole = _index_lines(brief, content)
    lines = whole
    try:
        moved = _entries_over_limit(lines, memory_dir)
        if moved and not any(map(links_to_archives, content.split("\n"))):
            # The first lines to leave this index, so it has to say where they went. A
            # link in the brief does not count, because the next brief replaces it.
            lines = _index_lines(brief, f"{ARCHIVES_POINTER}\n\n{content}")
            moved = _entries_over_limit(lines, memory_dir)
        placed = archive(memory_dir, moved)
    except IndexCannotFit as exc:
        return _index_text(whole), {"reason": str(exc)}
    except (OSError, LockTimeoutError) as exc:
        return _index_text(whole), {"reason": f"its archive could not be written ({exc})"}
    kept = without(lines, moved)
    if not placed:
        return _index_text(kept), {}
    others = sum(1 for entry in moved if not entry.record and entry.text.strip())
    return _index_text(kept), {"lines_kept": len(kept), "moved_to": placed, "other_lines_moved": others}


def _read_memory_index(memory_file: Path) -> Optional[str]:
    """MEMORY.md's text, "" when absent, or None when it exists but cannot be read.

    Read as UTF-8, which is how locked_write and Claude Code write it. With no
    encoding Python used the locale default -- cp1252 on Windows -- so every
    non-ASCII character was double-encoded on each /save, compounding run after
    run. None, never "", for an unreadable file: falling through with an empty
    string made the caller replace the whole MEMORY.md with the brief, silently
    deleting every pointer in it.
    """
    if not memory_file.exists():
        return ""
    try:
        return memory_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _pointers_inside_brief(content: str) -> List[str]:
    """Every pointer line between the brief markers, in order, each once.

    A session that wrote a pointer inside the block used to lose it with no message,
    because every save replaces the whole block (GRIP#9327). The brief's own bullets
    read "- [tag] text", with a space after the bracket, so they are never pointers.
    This scans the region strip_brief_section deletes, from the first START marker to
    the first END marker, so the rescue and the strip agree. Only a newline ends a line
    here: splitlines also splits at U+2028, a form feed and six other characters, and
    everything behind one was lost."""
    start_idx = content.find(BRIEF_START_MARKER)
    end_idx = content.find(BRIEF_END_MARKER)
    if start_idx == -1 or end_idx < start_idx:
        return []
    block = content[start_idx + len(BRIEF_START_MARKER):end_idx]
    lines = (line.rstrip() for line in block.split("\n"))
    return list(dict.fromkeys(line for line in lines if pointer_target(line)))


def _keep_rescued_pointers(rescued: List[str], ai_content: str) -> str:
    """``ai_content`` with every rescued pointer at its top, just below the new END
    marker. Any other copy of a rescued pointer is dropped, so one copy stays, and
    the size limits then judge it by the age of its record like every other pointer.
    With nothing rescued the text is unchanged."""
    if not rescued:
        return ai_content
    moved = set(rescued)
    rest = [line for line in ai_content.split("\n") if line.rstrip() not in moved]
    return "\n".join(rescued + rest)


def inject_into_memory(project_path: str, compact_brief: str) -> bool:
    """Write the compact brief into the project's memory/MEMORY.md.

    Returns True when the index was written. False means it is as it was before: it
    could not be read or written, or another writer held its lock. The reason goes
    to stderr.

    The index is read, changed and written under the one lock every writer of it
    takes, so a pointer another session adds in between is never discarded. When the
    result is over a size limit, the pointers it has no room for move to an
    archive file first (``_fit_to_limits``).
    """
    memory_dir = PROJECTS_DIR / encode_project_path(project_path) / "memory"
    memory_file = memory_dir / "MEMORY.md"
    note: Dict[str, Any] = {}

    def _modify(existing: str) -> str:
        # Replace the old brief, and keep every pointer written inside it.
        rescued = _pointers_inside_brief(existing)
        content = _keep_rescued_pointers(rescued, strip_brief_section(existing).strip("\n"))
        text, trimmed = _fit_to_limits(compact_brief, content, memory_dir)
        note.update(trimmed)
        return text

    try:
        locked_read_modify_write(memory_file, _modify, reader=_read_memory_index)
    except (OSError, LockTimeoutError) as exc:
        _warn(f"WARNING: {_index_name(memory_file)} was not updated: {exc}")
        return False
    if note:
        _log_trim(memory_file, note)
    return True


def format_rules_brief(
    instance: Dict[str, Any],
    achievements: List[Dict[str, Any]],
    kono_memories: List[Dict[str, Any]],
    project_path: str = "",
    strategy_transfers: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Format a compact session context for rules/ auto-loading (~300 tokens)."""
    lines = [
        "# Previous Session Context",
        "",
        "MANDATORY: At session start, present the Remaining Work items below",
        "as the FIRST output. Format: 'Open items from last session:' + bullets.",
        "Then ask which to continue. Skip if no Remaining Work or user has a new request.",
        "Only use this context if working in the same project.",
        "",
    ]

    # Project identifier for compartmentalization
    if project_path:
        lines.append("Project: {}".format(project_path))

    # One-line summary
    lineage_info = instance.get("lineage", {})
    gen = lineage_info.get("lineage_depth", 0)
    branch = lineage_info.get("branch", "main")
    msg_count = instance.get("conversation", {}).get("message_count", 0)
    siblings = lineage_info.get("siblings", [])
    latest_achievement = achievements[0]["achievement"] if achievements else "No recent work"

    summary = "Gen {} | Branch: {} | {} messages | Last: {}".format(
        gen, branch, msg_count, latest_achievement
    )
    # Show tree structure when branches/forks exist
    if siblings:
        summary += " | Siblings: {}".format(", ".join(siblings[:3]))
    fork_point = lineage_info.get("fork_point")
    if fork_point and branch != "main":
        summary += " | Forked from: {}".format(fork_point)
    lines.append(summary)
    lines.append("")

    # Active state — unified canonical "## Next Step" block (council §3.3).
    # Replaces the divergent "## Open Items (Action Required)" + "## Blockers"
    # renderer; now flows through next_step_block.next_step_lines so both the
    # warm-start (kono_preload) and session-end (--write-rules) paths emit an
    # identical format into rules/session-context.md.
    lines.extend(next_step_block.next_step_lines(instance.get("next_up")))

    # Recent achievements (top 6, deduplicated)
    if achievements:
        lines.append("## Recent Achievements")
        for a in achievements[:6]:
            lines.append("- Gen {}: {}".format(a["gen"], a["achievement"]))
        lines.append("")

    # Key memories (top 3, unique, project-specific)
    if kono_memories:
        lines.append("## Key Memories")
        for mem in kono_memories[:3]:
            perm = "permanent" if mem["is_permanent"] else "transient"
            content = mem["content"]
            if len(content) > 120:
                content = content[:117] + "..."
            lines.append("- [{}] {}".format(perm, content))
        lines.append("")

    # Strategy transfers (permanent memories from other projects)
    if strategy_transfers:
        lines.append("## Strategy Transfer")
        lines.append("Proven patterns from other projects (permanent, cross-validated):")
        for t in strategy_transfers[:3]:
            lines.append("- [{}] {}".format(t["source_project"], t["content"]))
        lines.append("")

    return "\n".join(lines)


def write_rules_file(content: str) -> bool:
    """Write session context to rules/ for Claude Code auto-loading."""
    rules_file = CLAUDE_DIR / "rules" / "session-context.md"
    try:
        rules_file.write_text(content, encoding="utf-8")
        return True
    except OSError:
        return False


def _parse_args(argv: List[str]) -> Dict[str, Any]:
    inject_memory = False
    write_rules = False
    skip_if_no_instance = False
    flags = {"--inject-memory", "--write-rules", "--skip-if-no-instance"}
    args = [a for a in argv[1:] if a not in flags]
    if "--inject-memory" in argv:
        inject_memory = True
    if "--write-rules" in argv:
        write_rules = True
    if "--skip-if-no-instance" in argv:
        skip_if_no_instance = True

    if len(args) < 1:
        print(
            "Usage: python3 unified-memory-brief.py [--inject-memory] "
            "[--write-rules] [--skip-if-no-instance] <project_path>",
            file=sys.stderr,
        )
        sys.exit(1)

    return {
        "project_path": args[0],
        "inject_memory": inject_memory,
        "write_rules": write_rules,
        "skip_if_no_instance": skip_if_no_instance,
    }

def _build_achievement_keywords(achievements: list) -> list:
    """Extract keyword hints from recent achievements for KONO recall."""
    stop = {"feat:", "fix:", "chore:", "docs:", "refactor:", "test:",
            "the", "for", "with", "from", "that", "this", "into"}
    kw = []
    for a in achievements[:4]:
        words = [w for w in a["achievement"].split() if len(w) > 4 and w.lower() not in stop]
        kw.extend(words[:2])
    return kw


def _run_inject(project_path: str, instance, achievements: list) -> bool:
    """Update MEMORY.md and say on stderr whether that worked."""
    injected = inject_into_memory(project_path, format_compact_brief(instance, achievements))
    if injected:
        print("[MEMORY] Compact brief injected into MEMORY.md", file=sys.stderr)
    else:
        print("[MEMORY] Failed to inject into MEMORY.md", file=sys.stderr)
    return injected


def _run_write_rules(project_path: str, instance, achievements: list, kono_memories: list) -> None:
    strategy_transfers = recall_strategy_transfers(project_path)
    rules_content = format_rules_brief(
        instance, achievements, kono_memories,
        project_path=project_path,
        strategy_transfers=strategy_transfers,
    )
    if write_rules_file(rules_content):
        print("[RULES] Session context written to rules/session-context.md", file=sys.stderr)
    else:
        print("[RULES] Failed to write rules file", file=sys.stderr)


def main():
    """Main execution for unified memory brief generation."""
    parsed_args = _parse_args(sys.argv)
    project_path = parsed_args["project_path"]
    skip_if_no_instance = parsed_args["skip_if_no_instance"]

    # In skip mode the loud "no instance (index.json missing)" diagnostic is
    # suppressed (quiet=True) — a not-yet-initialised project is expected for a
    # best-effort caller, so we emit a calm skip note instead of an alarm.
    instance = load_latest_instance(project_path, quiet=skip_if_no_instance)
    if not instance:
        if skip_if_no_instance:
            # Best-effort caller (e.g. grip_save) opted in: a project with no
            # GRIP instance has nothing to inject — a clean no-op, not a
            # failure. Exit 0 with a calm note so the caller's pass/fail tally
            # is not inflated. The default (flag absent) preserves the
            # documented exit-1 contract for callers that detect no-instance.
            print(
                f"[memory-brief] skipped: no GRIP instance for {project_path!r} "
                "(not initialised) — nothing to inject (best-effort no-op)",
                file=sys.stderr,
            )
            sys.exit(0)
        sys.exit(1)

    achievements = extract_achievement_timeline(instance)
    kono_memories = deduplicate(
        achievements,
        recall_permanent_memories(project_path, achievement_keywords=_build_achievement_keywords(achievements)),
    )

    print(format_brief(instance, achievements, kono_memories))

    failed = parsed_args["inject_memory"] and not _run_inject(project_path, instance, achievements)
    if parsed_args["write_rules"]:
        _run_write_rules(project_path, instance, achievements, kono_memories)
    if failed:
        # /save judges this step by its exit code (grip_save._run), so an index that
        # could not be updated must not leave it at 0.
        sys.exit(1)


if __name__ == "__main__":
    main()
