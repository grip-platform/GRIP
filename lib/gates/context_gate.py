"""Context Gate - Token estimation, state management, checkpoint logic.

Extracted from hooks/context-gate-hook.py (#933).
Continues the pattern established by bash_gates.py, git_gates.py, security_gates.py.
"""

import json
import math
import os
import subprocess
import time
from pathlib import Path

# Configuration - Dynamic thresholds via ACE (Adaptive Context Extension)
# Dual-context import (mirrors evaluator.py / AGORA #3466): hooks import this
# package by BARE name with only ~/.claude/lib on sys.path (script mode — no
# cwd entry), where the `lib.` package root does not exist. The bare fallback
# keeps the WHOLE gates package importable there; without it, gates/__init__
# dies at this line and every dependent hook silently loses its yolo bypass
# (the 2026-07-13 yolo_quality deadlock — gate-resolution-escape-hatch.md).
try:
    from lib.state_manager import load_state
    from lib.atomic_write import atomic_write_json
    from lib.grip_tier import configured_assumed_window as _tier_assumed_window
except ImportError:  # imported with ~/.claude/lib (not ~/.claude) on path
    from state_manager import load_state
    from atomic_write import atomic_write_json
    from grip_tier import configured_assumed_window as _tier_assumed_window


def get_context_limits() -> tuple:
    """Get context limits, in order of precedence.

    1. Env var CONTEXT_GATE_MAX — always wins (backward compat).
    2. The model-state file's own context_window, when model-state-manager.py
       has actually recorded one (set by model-state-manager.py).
    3. The plan-tier envelope's assumed_window (lib/grip_tier.py) — tier from
       GRIP_TIER env, else the persisted tier config, NEVER
       grip_tier.detect_tier(). detect_tier() shells out to the macOS
       `security` CLI, and this function re-resolves on EVERY PreToolUse
       tool call — a subprocess spawn in that hot path is a per-call cost
       and a platform dependency this gate must never carry. Without this
       step, a Claude Pro session (only a 200K window) was assumed to have
       1,000,000, so a 30% soft checkpoint fired at 300K instead of 60K.
    4. 1,000,000 — the historical default (API/pay-as-you-go, or a tier that
       is unset / unresolvable without detection).

    Returns (context_max, is_extended) tuple.
    """
    # 1. Env var override takes highest precedence.
    env_max = os.environ.get("CONTEXT_GATE_MAX")
    if env_max:
        return int(env_max), False

    # 2. Model state, when model-state-manager.py actually recorded a window.
    try:
        state = load_state("model-state")
        if state and state.get("context_window"):
            return state["context_window"], state.get("extended", False)
    except Exception:
        pass

    # 3. The tier envelope — never via detection (see docstring point 3).
    try:
        assumed = _tier_assumed_window()
        if assumed:
            return assumed, False
    except Exception:
        pass

    # 4. Final fallback: the full 1M window.
    return 1000000, False


_ctx_max, _is_extended = get_context_limits()
CONTEXT_MAX = _ctx_max
CONTEXT_IS_EXTENDED = _is_extended
# Defaults: WARNING 50% (early background checkpoint), CRITICAL 85% (auto-compact threshold
# per Rule 8 in rules/efficiency-rules.md). The prior 70% default caused premature autonomous-
# loop termination at 74% on 1M Opus contexts — V>> 2026-05-12: "for autonomous loops this is
# the ultimate failure mode". Raised to 85% to maximise InfiniteMachine runway before /compact
# is signalled. grip-hal overrides these per provider via the same env vars.


def _thresholds(context_max: int) -> tuple[int, int]:
    """(warning, critical) for a window: 50% and 85%, unless the env sets absolute values."""
    warning = int(os.environ.get("CONTEXT_GATE_WARNING", int(context_max * 0.50)))
    critical = int(os.environ.get("CONTEXT_GATE_CRITICAL", int(context_max * 0.85)))
    return warning, critical


CONTEXT_WARNING, CONTEXT_CRITICAL = _thresholds(CONTEXT_MAX)
#: Where CONTEXT_MAX came from: "configured" (CONTEXT_GATE_MAX, the model-state
#: file, the plan tier or the 1,000,000 default) or "reported" (the size Claude
#: Code sent with this hook call). The orchestrator writes it into the state file.
WINDOW_SOURCE = "configured"
#: The largest window a report may name; anything bigger is a malformed payload.
_MAX_REPORTED_WINDOW = 100_000_000


def _valid_window(size) -> int | None:
    """``size`` as a whole positive token count up to _MAX_REPORTED_WINDOW, else None.

    A boolean, text, NaN, a fraction, zero or a negative number is no window.
    JSON may carry a whole number as 200000.0, so a whole float is accepted.
    """
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return None
    if isinstance(size, float) and not (math.isfinite(size) and size.is_integer()):
        return None
    return int(size) if 0 < size <= _MAX_REPORTED_WINDOW else None


def reported_window(payload) -> int | None:
    """The context window size Claude Code reports to this hook call, or None.

    Since Claude Code 2.1.345, tool, permission and Stop hooks receive
    ``context_window.context_window_size``: the size of THIS session's window as
    the harness runs it. A payload without a valid one is no report, so the gate
    keeps the limits it resolved at import.
    """
    window = payload.get("context_window") if isinstance(payload, dict) else None
    return _valid_window(window.get("context_window_size")) if isinstance(window, dict) else None


def use_reported_window(size) -> bool:
    """Adopt a reported window as this call's CONTEXT_MAX; True when adopted.

    The reported size outranks the model-state file, the plan-tier envelope and
    the 1,000,000 default, which are estimates of a window the harness now names
    outright. It never outranks CONTEXT_GATE_MAX, the operator's explicit
    override, and absolute CONTEXT_GATE_WARNING and CONTEXT_GATE_CRITICAL values
    still apply. Each hook call is its own process, so the limits set here last
    for the one call that reported them.
    """
    global CONTEXT_MAX, CONTEXT_WARNING, CONTEXT_CRITICAL, WINDOW_SOURCE
    window = _valid_window(size)
    if window is None or os.environ.get("CONTEXT_GATE_MAX"):
        return False
    CONTEXT_MAX = window
    CONTEXT_WARNING, CONTEXT_CRITICAL = _thresholds(window)
    WINDOW_SOURCE = "reported"
    return True


def _env_int(name: str, default: int) -> int:
    """Read a positive int from the environment, falling back on anything unparseable.

    Deliberately total: this module is imported by a PreToolUse hook that runs on
    EVERY tool call, so a malformed env var must never raise at import time.
    """
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# Width, in percentage points, of an advisory band. The below-critical advisory
# speaks at most ONCE per band per session: crossing 50 -> 60 -> 70 -> 80 is news,
# 65 -> 66 is not. Before this the advisory carried a warn-once boolean that could
# not hold across concurrent sessions (see get_session_state), so the identical
# sentence was re-emitted on essentially every tool call.
CONTEXT_ADVISORY_BAND = _env_int("CONTEXT_GATE_ADVISORY_BAND", 10)

# Soft checkpoint thresholds (background save, non-blocking).
# Scaled to 50/85 warning/critical: checkpoints at 30/45/60 keep the gradient intact and
# fire well below the auto-compact threshold so state is preserved if a compact is missed.
SOFT_CHECKPOINTS = [20, 40, 60] if CONTEXT_IS_EXTENDED else [30, 45, 60]

# State files for tracking
CLAUDE_DIR = Path(os.environ.get("CLAUDE_DIR_OVERRIDE", str(Path.home() / ".claude")))
STATE_FILE = CLAUDE_DIR / "state" / "features" / "context-gate-state.json"

# Sidecar written by statusline-command.sh with CC's authoritative context percentage.
# More accurate than JSONL scan: includes system-prompt injection, survives compaction.
_NATIVE_CONTEXT_FILE = CLAUDE_DIR / "state" / "features" / "cc-native-context.json"

# Token estimation cache: avoid re-parsing JSONL on every tool call
_token_cache = {"mtime": 0.0, "size": 0, "estimate": 0}

# Logging function - set by hook at import time via configure_logging()
_log_hook = None


def _per_session_native_path(session_id: str) -> Path:
    return _NATIVE_CONTEXT_FILE.with_name(f"cc-native-context-{session_id}.json")


def _read_json_object(path: Path) -> dict | None:
    """The JSON object that ``path`` holds, or None. Never raises.

    None stands for a file that is absent, cannot be read, is not JSON, or holds
    JSON that is not an object. Every caller runs on each tool call, and the hook
    treats an exception from this module as a crashed security gate: it then
    refuses every tool but Read, Grep, Glob, AskUserQuestion and edits to gate
    code. Measured on Windows 11 on 2026-12-08, with the reads that this one
    replaces: two undecodable bytes raised UnicodeDecodeError, a 5,000-digit
    integer raised ValueError, and 100,000 nested brackets raised RecursionError.
    None of the three is a json.JSONDecodeError or an OSError, the only errors
    those reads named. A file that held ``[]`` or ``null`` gave a value with no
    ``get``, and the caller raised AttributeError.

    The text is read as UTF-8, which is what atomic_write_json writes. With no
    encoding named, Windows read it as cp1252, and a sound file that held an A
    with an acute accent raised UnicodeDecodeError there. A byte-order mark is
    skipped, as lib/json_utils.py does: Windows PowerShell 5.1 writes one.

    An absent file is the usual case and is not logged. Every other failure gets
    one log line with the file's name and the kind of error, never the file's text.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except Exception as error:  # noqa: BLE001 -- no state file is worth a refused tool call
        _log("WARN", f"{path.name} could not be read as a JSON object: {type(error).__name__}")
        return None
    if not isinstance(data, dict):
        _log("WARN", f"{path.name} could not be read as a JSON object: it holds {type(data).__name__}")
        return None
    return data


def _finite_number(value) -> int | float | None:
    """``value`` when it is a finite number, else None. A bool is no number here.

    A state file is input. json.loads gives NaN and Infinity for those two words,
    and text, null or a list where a number was written. Each of them raised in a
    subtraction, in int() or in a comparison (measured 2026-12-08). An integer of
    400 digits is no finite number either: math.isfinite and every sum with a
    float raise OverflowError for it.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _percentage_can_be_used(value) -> bool:
    """True for a finite number whose product with the window size is finite too.

    The gate multiplies the percentage by the window size. A percentage of 1e305
    is finite, its product with a window of 1,000,000 tokens is not, and the
    conversion of that product to an int raised OverflowError (measured
    2026-12-08). Nothing else is asked of a percentage here: a reading of 1,500
    or of -5 is used as it was before. Whether such a reading deserves trust is
    a separate question, which this function does not answer.
    """
    number = _finite_number(value)
    return number is not None and math.isfinite(float(number) * CONTEXT_MAX)


def _native_reading_is_usable(data: dict, max_age: int) -> bool:
    """False for a reading that is stale, whose time is no finite number, or whose
    percentage is present and cannot be used (see _percentage_can_be_used)."""
    stamp = _finite_number(data.get("ts", 0))
    if stamp is None or time.time() - stamp >= max_age:
        return False
    pct = data.get("pct")
    return pct is None or _percentage_can_be_used(pct)


def _load_native_payload(path: Path, max_age: int) -> dict | None:
    """The status line's reading in ``path``, or None when it must not be used.

    It must not be used when the file is damaged, when it is older than
    ``max_age`` seconds, when its time or its window size is no finite number, or
    when its percentage is present and cannot be used (see
    _percentage_can_be_used). The caller then estimates from the transcript, as
    it always did for a stale file.
    Until 2026-12-08 the time and the window size were used outside the try, so a
    file that held ``[]``, ``null`` or text in one of those fields raised. A time
    of NaN or Infinity did not raise: it made a stale reading count as fresh for
    ever.
    """
    data = _read_json_object(path)
    if data is None or not _native_reading_is_usable(data, max_age):
        return None
    native_max = _finite_number(data.get("context_max", 0))
    if native_max is None:
        return None
    native_max = int(native_max)
    if native_max > 0:
        ratio = max(native_max, CONTEXT_MAX) / min(native_max, CONTEXT_MAX)
        if ratio > 2.0:
            return None  # HAL provider mismatch — fall back to JSONL estimate
    return data


def _read_cc_native_context(
    max_age: int = 300, session_id: str | None = None
) -> dict | None:
    """Return CC-native context data written by statusline for THIS session.

    The statusline receives context_window.used_percentage directly from CC's
    in-memory state (accurate, includes system-prompt injection, survives compaction).
    This is the authoritative source — always prefer it over the JSONL estimate.

    Per-session isolation: when session_id is provided, prefer
    `cc-native-context-{session_id}.json`. The legacy global path is consulted
    only as a fallback AND only if its embedded session_id matches the caller's,
    so a parallel session's pct can never trip this session's gate.
    """
    if session_id:
        data = _load_native_payload(_per_session_native_path(session_id), max_age)
        if data is not None:
            return data
    legacy = _load_native_payload(_NATIVE_CONTEXT_FILE, max_age)
    if legacy is None:
        return None
    legacy_session = legacy.get("session_id")
    if session_id and legacy_session and legacy_session != session_id:
        return None  # Cross-session contamination guard
    return legacy


def configure_logging(log_fn):
    """Set the logging function used by this module.

    Called by the hook after import to wire up log_hook.
    """
    global _log_hook
    _log_hook = log_fn


def _log(level: str, message: str):
    """Internal log helper that delegates to configured log_hook."""
    if _log_hook:
        _log_hook(level, message)


_MEMORY_STATUSES = ("PENDING", "BUG", "IN PR", "IN PROGRESS", "IN ISSUE")


def _content_chars(content) -> int:
    """Char length of a message content field (str or list of text blocks)."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(b.get("text", "")) for b in content if isinstance(b, dict))
    return 0


def _extract_entry_chars(entry: dict) -> int:
    """Sum content + tool_input + tool_output char lengths for one JSONL entry."""
    total = 0
    msg = entry.get("message")
    if isinstance(msg, dict):
        total += _content_chars(msg.get("content", ""))
    if "tool_input" in entry:
        total += len(json.dumps(entry["tool_input"]))
    if "tool_output" in entry:
        total += len(str(entry.get("tool_output", "")))
    return total


def _extract_usage_tokens(entry: dict) -> int | None:
    """Extract API-reported total input tokens from a JSONL entry.

    Claude Code writes the API's usage payload to each assistant turn's
    ``message.usage`` field. The real context load per turn is the sum of:
      - input_tokens              (fresh input, typically small)
      - cache_read_input_tokens   (replayed from prompt cache — the bulk)
      - cache_creation_input_tokens (newly cached segments)

    Returns None when the entry has no usage data.
    """
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    total = (
        usage.get("input_tokens", 0)
        + usage.get("cache_read_input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
    )
    return total if total > 0 else None


def _is_compaction_boundary(entry: dict) -> bool:
    """True if this JSONL entry is Claude Code's compaction-boundary marker.

    Verified against live transcripts (~/.claude/projects/*/*.jsonl, 2026-06-02):
    the harness writes a ``{"type": "system", "subtype": "compact_boundary",
    "compactMetadata": {...}}`` system entry at each ``/compact``. After it, the
    on-disk JSONL still retains every pre-compaction line, but the IN-MEMORY
    context is now small (``compactMetadata.postTokens``, ~20k). Any
    ``message.usage`` recorded BEFORE this marker reflects the discarded
    pre-compaction context and must not be treated as live (see
    ``_latest_usage_tokens``).
    """
    return entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def _boundary_post_tokens(entry: dict) -> int | None:
    """Authoritative post-compaction context size from a boundary entry, or None.

    ``compactMetadata.postTokens`` is the harness's own count of the context
    retained after the compaction (~20k in practice) — strictly better than a
    char estimate. Returns None when the field is absent or non-positive, so the
    caller degrades gracefully to the char heuristic (a future boundary variant
    without ``postTokens`` never raises).
    """
    meta = entry.get("compactMetadata")
    if not isinstance(meta, dict):
        return None
    post = meta.get("postTokens")
    # bool is an int subclass — exclude it; reject NaN/inf so int() can't raise.
    if isinstance(post, bool) or not isinstance(post, (int, float)):
        return None
    if not math.isfinite(post) or post <= 0:
        return None
    # Sanity ceiling: a post-compaction size cannot exceed the context window.
    # An implausible value (corrupt/garbage) degrades to the char heuristic
    # rather than feeding a bogus token count straight into the gate.
    if post > CONTEXT_MAX:
        return None
    return int(post)


def _latest_usage_tokens(path: str) -> int | None:
    """Return the most recent turn's total input tokens, or None.

    Reverse-scans JSONL to find the last entry with usage data. The returned
    value is the API-authoritative per-turn context size — NOT a sum across
    turns, because each assistant turn re-sends the full history.

    Compaction-aware: the scan STOPS at the last ``compact_boundary`` marker.
    A ``message.usage`` from before that boundary is stale (it describes the
    context the harness already discarded). If the reverse-scan reaches the
    boundary before finding any post-boundary usage, it returns the boundary's
    own ``compactMetadata.postTokens`` (the harness-authoritative post-compaction
    size) when present, else None so the caller falls back to a char estimate
    over post-boundary content only — either way the gate never sees the stale
    pre-compaction number. Transcripts with no boundary are scanned to the start
    exactly as before (byte-identical behaviour).
    """
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except (OSError, UnicodeError):
        return None  # read/decode failure → fail-safe; caller falls back to char/0
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if _is_compaction_boundary(entry):
            # No live usage after the last compaction. Prefer the harness's own
            # authoritative postTokens; None falls through to the char heuristic.
            return _boundary_post_tokens(entry)
        tokens = _extract_usage_tokens(entry)
        if tokens is not None:
            return tokens
    return None


def _sum_jsonl_content_chars(path: str) -> int:
    """Sum char content, counting only entries AFTER the last compaction boundary.

    Forward-scan: a ``compact_boundary`` marker resets the accumulator, so when
    the JSONL still holds pre-compaction lines on disk the heuristic measures
    only the small post-compaction slice — never the discarded history. With no
    boundary present this sums the whole file exactly as before.
    """
    total = 0
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _is_compaction_boundary(entry):
                    total = 0  # discard pre-compaction content; count post-boundary only
                    continue
                total += _extract_entry_chars(entry)
    except (OSError, UnicodeError):
        return 0  # read/decode failure → fail-safe 0 (estimate_tokens: unknown)
    return total


def estimate_tokens_from_jsonl(transcript_path: str) -> int:
    """Estimate token count from conversation JSONL file.

    Prefers API-reported usage counts when available (authoritative), falling
    back to a char-based heuristic for transcripts without usage data.

    Why the fallback matters: the chars/4 heuristic severely undercounts
    because it misses the re-injected system prompt, tool-result blocks, and
    prompt-cache replays that make up the bulk of each turn. A session
    measured at 508k tokens by the API surfaced as 30k chars/4 via the
    heuristic — a 17× undercount that silenced the soft-checkpoint gates.

    Performance optimization (#165): caches result keyed on file mtime+size.
    Only re-parses the JSONL when the transcript has actually changed.
    """
    if not transcript_path or not Path(transcript_path).exists():
        return 0
    try:
        st = os.stat(transcript_path)
        cur_mtime, cur_size = st.st_mtime, st.st_size
    except OSError:
        return 0
    if cur_mtime == _token_cache["mtime"] and cur_size == _token_cache["size"]:
        return _token_cache["estimate"]

    # PRIMARY: API-reported usage (authoritative)
    usage_tokens = _latest_usage_tokens(transcript_path)
    if usage_tokens is not None:
        estimate = usage_tokens
    else:
        # FALLBACK: char-based heuristic for transcripts without usage data
        estimate = _sum_jsonl_content_chars(transcript_path) // 4

    _token_cache["mtime"] = cur_mtime
    _token_cache["size"] = cur_size
    _token_cache["estimate"] = estimate
    return estimate


_NUMBER_FIELDS = ("announced_band", "cleanup_started")


def _drop_wrong_typed_fields(state: dict) -> dict:
    """``state`` without each field whose value has the wrong type.

    On the path of a tool call the gate computes with three fields. It compares
    ``announced_band``, subtracts ``cleanup_started`` from the clock, and tests
    membership in ``triggered_checkpoints``. Text or null in one of them raised
    TypeError (measured 2026-12-08). A dropped field reads as its default,
    because each of those uses is a ``get`` with a default.
    """
    for name in _NUMBER_FIELDS:
        if name in state and _finite_number(state[name]) is None:
            del state[name]
    if not isinstance(state.get("triggered_checkpoints", []), list):
        del state["triggered_checkpoints"]
    return state


def get_state() -> dict:
    """Load the shared state, or its default. Never raises (see _read_json_object)."""
    state = _read_json_object(STATE_FILE)
    if state is None:
        return {"warning_issued": False, "session_id": None, "triggered_checkpoints": []}
    return _drop_wrong_typed_fields(state)


def save_state(state: dict):
    """Save state to file ATOMICALLY (unique tmp + os.replace via atomic_write_json).

    A bare write_text truncates the file mid-write; the gate runs as a PreToolUse
    hook on EVERY tool call across all 5+ sessions, so a concurrent get_state() in
    another session could read the truncated file, hit the except, and fall back to
    the DEFAULT — silently resetting warning_issued / triggered_checkpoints. Atomic
    write removes that window. Same data, same gate behaviour; only the write is now
    atomic (AGORA #3462 #1, V>>-approved).

    Never raises. The file is a snapshot for the status line, and the next tool
    call of any session writes it again, so a write that fails costs one stale
    reading. On Windows a file that another process has open cannot be replaced:
    os.replace fails there with PermissionError (WinError 5). This PC recorded
    that four times between 2026-10-16 and 2026-12-08, each time as a crashed
    security gate. With the file held open, the hook refused a Bash call
    (measured 2026-12-08).
    """
    try:
        atomic_write_json(STATE_FILE, state)
    except Exception as error:  # noqa: BLE001 -- a stale snapshot is worth less than the tool call
        _log("ERROR", f"Context gate state was not saved: {error!r}")


def advisory_band(usage_percent: float) -> int:
    """Lower edge of the advisory band containing usage_percent (10 -> 60, 65 -> 60)."""
    return int(usage_percent // CONTEXT_ADVISORY_BAND) * CONTEXT_ADVISORY_BAND


def _per_session_state_path(session_id: str | None) -> Path:
    """Sidecar path holding ONE session's announce state.

    Mirrors the `cc-native-context-{session_id}.json` convention already used in
    this directory.
    """
    raw = str(session_id or "default")
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in raw)[:120] or "default"
    return STATE_FILE.with_name(f"context-gate-state-{safe}.json")


def get_session_state(session_id: str | None) -> dict:
    """Load the announce state belonging to THIS session only.

    Why this exists. The shared STATE_FILE is written by every concurrent session
    on every tool call, and the orchestrator resets its dedup flags whenever the
    file's `session_id` stamp does not match the caller. With two or more sessions
    live -- GRIP's normal operating state -- the sessions overwrite each other's
    stamp in turn, so each one finds a foreign stamp on its next call and resets
    the flags it had just set. The warn-once guard therefore never held, and the
    same advisory was re-announced on essentially every tool call.

    Keeping the announce state in a per-session file removes the shared mutable
    cell entirely: a session only ever reads and writes its own. That also closes
    a read-modify-write race the shared file had, since no two sessions write here.
    The shared STATE_FILE is still written unchanged for the statusline snapshot.

    Never raises (see _read_json_object). A damaged file reads as the default, and
    the session's next save replaces it. A field of the wrong type reads as its
    default too (see _drop_wrong_typed_fields).
    """
    data = _read_json_object(_per_session_state_path(session_id))
    if data is None:
        return {"announced_band": -1, "warning_saved": False, "triggered_checkpoints": []}
    return _drop_wrong_typed_fields(data)


def save_session_state(session_id: str | None, state: dict) -> None:
    """Persist one session's announce state. Never raises -- the gate must not break."""
    try:
        state["session_id"] = session_id
        state["updated_at"] = time.time()
        atomic_write_json(_per_session_state_path(session_id), state)
    except Exception:
        pass


def get_context_utilisation_snapshot() -> dict:
    """Structured snapshot of current context utilisation for banner rendering.

    Reads the state cache that context-gate-hook writes on every tool call
    (the same file `get_state()` returns). Returns a dict with:

      - pct:           `usage_percent` rounded to 1 decimal (float)
      - tokens_used:   `estimated_tokens` (int)
      - tokens_budget: `context_max` (int, defaults to CONTEXT_MAX)
      - session_id:    the session that last wrote the cache (str, may be empty)

    Distinct from `_get_context_gate_summary()`, which returns a formatted
    memory + git string for the 85% deny message. This helper is for callers
    that need structured numeric data (e.g. the `/save-exit` banner).
    """
    # Prefer CC native (written by statusline) — accurate post-compaction, includes
    # system-prompt injection that JSONL scan underestimates by up to 5x.
    cached_session = get_state().get("session_id", "")
    native = _read_cc_native_context(max_age=300, session_id=cached_session)
    if native and native.get("pct") is not None:
        pct = round(float(native["pct"]), 1)
        budget = CONTEXT_MAX
        return {
            "pct": pct,
            "tokens_used": int(pct * budget / 100),
            "tokens_budget": budget,
            "session_id": cached_session,
        }

    state = get_state()
    pct = round(state.get("usage_percent", 0.0), 1)
    budget = state.get("context_max", CONTEXT_MAX)
    return {
        "pct": pct,
        "tokens_used": int(pct * budget / 100),
        "tokens_budget": budget,
        "session_id": state.get("session_id", ""),
    }


def _scan_line_for_memory_status(line: str) -> str | None:
    """Return the first matching MEMORY.md status found on this line, or None."""
    for status in _MEMORY_STATUSES:
        if f"| {status}" in line:
            return status
    return None


def _memory_pending_summary() -> str:
    """Extract pending items from the latest MEMORY.md. Empty string on none/error."""
    try:
        memory_paths = list(CLAUDE_DIR.glob("projects/*/memory/MEMORY.md"))
        if not memory_paths:
            return ""
        memory_path = max(memory_paths, key=lambda p: p.stat().st_mtime)
        pending = []
        for line in memory_path.read_text(encoding="utf-8", errors="replace").split("\n"):
            status = _scan_line_for_memory_status(line)
            if not status:
                continue
            cols = line.split("|")
            if len(cols) >= 4:
                pending.append(f"#{cols[1].strip()} {cols[2].strip()[:60]} [{status}]")
        if not pending:
            return ""
        return f"MEMORY: {len(pending)} open items. Recent: {'; '.join(pending[-5:])}"
    except Exception as _e:
        _log("DEBUG", f"MEMORY.md summary failed: {_e}")
        return ""


def _git_cmd_out(*args) -> str:
    """Run a git command, return stripped stdout. Empty string on timeout/error."""
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=3,
        ).stdout.strip()
    except Exception:
        return ""


def _git_state_summary() -> str:
    """Compact git branch + uncommitted count + last commit. Empty string on error."""
    try:
        git_log = _git_cmd_out("log", "--oneline", "-3")
        if not git_log:
            return ""
        git_status = _git_cmd_out("status", "--porcelain")
        branch = _git_cmd_out("branch", "--show-current")
        changes = len(git_status.split("\n")) if git_status else 0
        return f"GIT: branch={branch}, {changes} uncommitted. Last: {git_log.split(chr(10))[0]}"
    except Exception as _e:
        _log("DEBUG", f"Git context summary failed: {_e}")
        return ""


def _get_context_gate_summary() -> str:
    """Build memory + git summary for context gate deny output (TODO #101 Part C).

    Only called when context gate triggers (85%+), so performance is acceptable.
    Returns a compact string with pending TODOs and git state for user awareness.
    """
    parts = [p for p in (_memory_pending_summary(), _git_state_summary()) if p]
    return " | ".join(parts) if parts else ""


def check_soft_checkpoints(estimated_tokens: int, state: dict, session_id: str,
                           *, allow_fn=None, save_fn=None) -> dict | None:
    """Mark each soft checkpoint that the session has reached, once. Starts nothing.

    A soft checkpoint is a mark in the context window (`SOFT_CHECKPOINTS`). The
    first time the session stands at or past one, this records the mark in
    `state`, writes one log line that names the session, and returns an allow
    whose message names the mark. One call marks one checkpoint.

    Until 2026-12-08 this also started `python3` with `lib/auto-memory-saver.py`
    and said "Background save triggered." That file was removed on 2026-03-06
    (dcc92e559), so from then on the start saved nothing, on any platform. The
    start was taken out and not repaired: whether a mark should save anything is
    an open design question, and the message now says only what is true. The
    transcript path, once the fourth positional argument, went with the start,
    so the optional arguments are keyword-only: a stale call fails at the call.

    Args:
        estimated_tokens: Current estimated token count.
        state: Context gate state dict.
        session_id: Current session ID, for the log line.
        allow_fn: The allow() function from the hook (for building responses).
        save_fn: Writer for `state`; defaults to the shared-file `save_state`.
            The orchestrator passes a per-session writer so `triggered_checkpoints`
            cannot be reset by another session -- without it, silencing the repeated
            advisory would simply expose the same repetition as re-fired checkpoints.
    """
    usage_percent = (estimated_tokens / CONTEXT_MAX) * 100

    triggered_checkpoints = state.get("triggered_checkpoints", [])

    for threshold in SOFT_CHECKPOINTS:
        if usage_percent >= threshold and threshold not in triggered_checkpoints:
            # Mark as triggered
            triggered_checkpoints.append(threshold)
            state["triggered_checkpoints"] = triggered_checkpoints
            (save_fn or save_state)(state)

            _log("CHECKPOINT", f"Soft checkpoint triggered at {threshold}% for session {session_id}")
            message = f"[SOFT CHECKPOINT {threshold}%] The session is at or past {threshold}% of its context window."
            if allow_fn:
                return allow_fn(message)
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
            }, "systemMessage": message}

    return None
