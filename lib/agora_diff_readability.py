"""Detect files AGORA could not actually read in a PR diff.

Origin: 2026-09-11. GRIP encrypts several paths with git-crypt
(``.gitattributes``: ``docs/restricted/**``, ``drafts/**``, ``docs/preps/**``,
``prep/**``, ``rules/operational-context.md``, ``facts/*.md``, ``facts/*.html``,
``data/genomes/*.json``, ...). Git renders an encrypted blob's diff as a binary
marker rather than text hunks, so the council receives no readable code — and
returned a verdict anyway, as though it had reviewed the change.

The measured instance (PR #5526, grip-platform/GRIP): one line plus a comment
changed in ``drafts/opensource-agpl/reverify.py``. The ENTIRE diff the council
received was 217 bytes::

    diff --git a/drafts/opensource-agpl/reverify.py b/drafts/opensource-agpl/reverify.py
    index 3e9cd6f1d..88513d1cb 100644
    Binary files a/drafts/opensource-agpl/reverify.py and b/drafts/opensource-agpl/reverify.py differ

AGORA returned ``DEFER CHANGES`` with 3/3 speakers. Speaker C (xAI Grok 4.3)
wrote, verbatim: *"The only visible update is a binary swap in one supporting
script, with no readable code changes supplied."* The council said out loud
that it could not see the change, and the pipeline still produced a verdict.

Why that matters more than one PR: ``rules/operational-context.md`` is a
Tier-1, always-loaded PARAMOUNT rules file, and it is encrypted. A PR editing
GRIP's operational doctrine would get an AGORA "review" over ciphertext, CI
would go green, and ``rules/exogenous-anchor-law.md`` would treat that verdict
as the exogenous ratification that authorises merge. It is not one. Per
CLAUDE.md's own AGORA-green rule, "absence-of-signal != PASS": a council that
reviewed ciphertext is nearer to "AGORA never ran" than to a PASS.

WHY THIS ANNOTATES RATHER THAN BLOCKS (``rules/gate-resolution-escape-hatch.md``
Invariant 1). Encryption is by design and permanent: an author cannot make the
diff readable, so a hard-red on an unreadable file would be a gate whose
blocked condition can NEVER be resolved — every PR touching an encrypted path
would be unmergeable forever, including the fix to an encrypted file. So this
module adds a LOUD signal and changes no verdict, no check conclusion, and no
validity gate. The escape hatch is that nothing is closed in the first place.

Pure functions, no I/O — the detector takes the diff string and returns what it
found.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# git-crypt stamps every encrypted blob with this NUL-delimited magic at byte 0.
# Source: git-crypt's own format (``\0GITCRYPT\0`` + 12-byte nonce). Verified
# 2026-09-11 against the real blob for ``rules/operational-context.md``:
#   00000000: 0047 4954 4352 5950 5400 7f97 ...  .GITCRYPT.....
_GITCRYPT_ASCII = "GITCRYPT"
_GITCRYPT_NUL = "\x00" + _GITCRYPT_ASCII
# What follows a flush-left ``GITCRYPT`` in SOURCE: an assignment, annotation,
# call, index or list separator. A blob's magic is followed by its version
# byte and nonce instead. See ``_looks_like_ciphertext``.
_SOURCE_AFTER_MAGIC = re.compile(r"\s*[=:(\[.,]")

# ``Binary files a/X and b/X differ`` — what git emits by default, and what the
# GitHub diff API actually served for PR #5526 (confirmed by fetching it).
_BINARY_FILES_RE = re.compile(
    r"^Binary files (?:a/)?(.+?) and (?:b/)?(.+?) differ\s*$",
)
# ``GIT binary patch`` — what ``git diff --binary`` emits (delta/literal blocks).
_BINARY_PATCH_RE = re.compile(r"^GIT binary patch\s*$")
# ``diff --git a/PATH b/PATH`` — the per-file header that scopes everything after it.
_DIFF_GIT_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)\s*$")

# Reason codes. Stable strings — they are rendered into the PR comment and fed
# to the judge, so a rename is a visible contract change, not a refactor.
REASON_BINARY_MARKER = "binary-marker"
REASON_BINARY_PATCH = "binary-patch"
REASON_GITCRYPT_MAGIC = "git-crypt-ciphertext"
# GRIP#10214: a file whose OWN .gitattributes sets export-ignore. Unlike the
# three reasons above, the diff hunk for this one IS ordinary, readable text
# -- the exclusion happens at `git archive` time, in the exported tree AGORA's
# full-file context, symbol check and quote gate read from, not in the diff
# the speakers see. Detected elsewhere (lib/agora_pr_tree.py::export_ignored_paths,
# which has the git clone and commit this module never touches) and folded in
# via mark_export_ignored.
REASON_EXPORT_IGNORED = "export-ignore"

_REASON_PHRASE = {
    REASON_BINARY_MARKER: (
        "git replaced the hunks with a binary marker — no line of this "
        "change was visible to the council"
    ),
    REASON_BINARY_PATCH: (
        "git emitted an encoded binary patch — the council saw an opaque "
        "blob, not source"
    ),
    REASON_GITCRYPT_MAGIC: (
        "the hunk carries git-crypt ciphertext (the \\0GITCRYPT\\0 magic) — "
        "the council read encrypted bytes, not code"
    ),
    REASON_EXPORT_IGNORED: (
        "this file's own .gitattributes marks it export-ignore — git archive "
        "leaves it out of the tree the full-file context, symbol check and "
        "quote gate read, so a concern quoting one of its lines can never be "
        "verified"
    ),
}


@dataclass(frozen=True)
class UnreadableFile:
    """One changed file the council could not actually read."""

    path: str
    reason: str

    @property
    def phrase(self) -> str:
        return _REASON_PHRASE.get(self.reason, "unreadable in the diff")


@dataclass(frozen=True)
class DiffReadability:
    """What a single scan of a unified diff found.

    ``total_files`` counts files the diff CLAIMS to change; ``unreadable``
    lists the subset whose content never reached the council.
    """

    total_files: int = 0
    unreadable: list[UnreadableFile] = field(default_factory=list)

    @property
    def any_unreadable(self) -> bool:
        return bool(self.unreadable)

    @property
    def all_unreadable(self) -> bool:
        """True when EVERY changed file was unreadable — the council reviewed
        nothing at all, which is the strongest form of this defect."""
        return bool(self.unreadable) and len(self.unreadable) >= self.total_files > 0

    @property
    def paths(self) -> list[str]:
        return [u.path for u in self.unreadable]


def mark_export_ignored(report: DiffReadability, paths: list[str]) -> DiffReadability:
    """Fold export-ignored files (decided elsewhere, from git) into ``report``.

    Pure: ``paths`` is computed by the caller (``lib/agora_pr_tree.py``'s
    ``export_ignored_paths``, which has the clone and the commit this module
    never touches) and only folded in here, the same way ``scan_diff_readability``
    already folds in git-crypt ciphertext and binary markers. A path already
    flagged for a stronger reason (e.g. the file is ALSO binary/encrypted)
    keeps its original, more specific reason.

    ``total_files`` is raised to at least the new unreadable count so
    ``all_unreadable`` stays sound even if a caller's path list ever disagrees
    slightly with this module's own diff-header scan — an export-ignored file
    is always counted as one of the PR's changed files in practice, since
    export-ignore has no effect on what ``git diff`` itself renders.
    """
    if not paths:
        return report
    flagged = {u.path: u.reason for u in report.unreadable}
    for p in paths:
        flagged.setdefault(p, REASON_EXPORT_IGNORED)
    unreadable = sorted(
        (UnreadableFile(path=p, reason=r) for p, r in flagged.items()),
        key=lambda u: u.path,
    )
    return DiffReadability(
        total_files=max(report.total_files, len(unreadable)),
        unreadable=unreadable,
    )


def _hunk_body(line: str) -> str | None:
    """Content of a hunk line (``+``/``-``/`` `` prefix), or None if not one.

    ``+++ b/x`` and ``--- a/x`` are FILE HEADERS, not content, and are excluded
    — otherwise every diff would look like it carried added content.
    """
    if line.startswith("+++ ") or line.startswith("--- "):
        return None
    if line[:1] in ("+", "-", " "):
        return line[1:]
    return None


def _looks_like_ciphertext(body: str) -> bool:
    """True when a hunk line's content carries the git-crypt magic.

    TWO narrow conditions, both chosen so that source code *mentioning*
    git-crypt cannot match — this very module, and the tests for it, contain
    the literal string ``GITCRYPT`` and must not flag themselves:

    1. ``\\0GITCRYPT`` anywhere in the body. A NUL byte cannot occur in source
       text, so this is unambiguous.
    2. Bare ``GITCRYPT`` at position 0 of the body. The magic sits at byte 0 of
       an encrypted blob, so it can only ever be the first thing on the line;
       any mention inside real source is indented, quoted, or mid-sentence.

    Condition 2 has one carve-out, measured 2026-10-12 on GRIP#7513: a
    flush-left IDENTIFIER named after the magic — ``GITCRYPT = b"\\x00GITCRYPT"``
    in tests/test_ste_voice_documents.py — was reported as ciphertext, and the
    council told the operator a plain test file needed a human with the key.
    In a real blob the magic is followed by its version byte and the nonce,
    never by the punctuation of an assignment, annotation, call or index, so
    bare ``GITCRYPT`` followed by optional spaces and one of ``= : ( [ . ,``
    is read as source.

    Known residual, stated rather than left to be discovered: a fixture written
    flush-left whose first characters are the bare magic, followed by anything
    but that punctuation, WOULD match. That is accepted — such a line genuinely
    looks like ciphertext, and tightening further would cost the
    NUL-stripped-transport case in condition 2. The carve-out's own residual
    is a NUL-stripped nonce that happens to start with that punctuation, about
    one line in eighty: a nonce whose first byte is ``=`` arrives as
    ``GITCRYPT=`` followed by eleven more nonce bytes, and that line is read as
    source. Condition 1 still catches it on any transport that keeps the NUL.
    """
    if _GITCRYPT_NUL in body:
        return True
    if not body.startswith(_GITCRYPT_ASCII):
        return False
    return _SOURCE_AFTER_MAGIC.match(body, len(_GITCRYPT_ASCII)) is None


def _matched_path(pattern: re.Pattern, line: str) -> str | None:
    """Post-change path from a two-path diff line, or None if it does not match.

    Both ``diff --git a/X b/Y`` and ``Binary files a/X and b/Y differ`` name the
    file twice. Prefer the ``b/`` (post-change) name; fall back to ``a/`` when
    the post-change side is ``/dev/null`` (a deletion).
    """
    match = pattern.match(line)
    if not match:
        return None
    before, after = match.group(1), match.group(2)
    return before if after == "/dev/null" else after


def changed_file_paths(diff: str) -> list[str]:
    """Every file ``diff --git`` names in ``diff``, ONE canonical POST-CHANGE
    path each, in first-seen order.

    Reuses the same header this module's own scan reads (``_matched_path``
    over ``_DIFF_GIT_RE``), so a rename yields only its NEW name, never the
    old one, and no basename alias is ever added -- unlike
    ``lib.agora_pr_review._extract_diff_files``, which deliberately adds a
    basename beside each full path for a different purpose (Speaker
    text-grounding against either spelling). A caller checking a real git
    attribute against the tree (export-ignore) needs exactly the paths the
    tree can actually have, nothing else (GRIP#10214, Codex review on
    GRIP#10240, PRRT_kwDOQxAegc6-RI8n).
    """
    paths: list[str] = []
    for line in (diff or "").splitlines():
        matched = _matched_path(_DIFF_GIT_RE, line)
        if matched and matched not in paths:
            paths.append(matched)
    return paths


def _record(seen: list[str], path: str) -> None:
    """Append a changed-file path once, preserving first-seen order."""
    if path and path != "/dev/null" and path not in seen:
        seen.append(path)


def _scan_into(diff: str, seen: list[str], flagged: dict[str, str]) -> None:
    """Walk the diff once, recording changed files and the unreadable ones.

    Recognises all three shapes git produces for an encrypted blob (each
    verified empirically 2026-09-11 against real git output): the default
    ``Binary files ... differ`` marker, the ``GIT binary patch`` block from
    ``git diff --binary``, and a ``git diff --text`` hunk carrying the
    git-crypt magic. First reason per path wins.
    """
    current: str | None = None
    for line in diff.splitlines():
        header = _matched_path(_DIFF_GIT_RE, line)
        if header:
            current = header
            _record(seen, current)
            continue
        # Self-describing: the marker carries its own paths, so an unreadable
        # file is still detected when no `diff --git` header preceded it.
        marker = _matched_path(_BINARY_FILES_RE, line)
        if marker:
            current = current or marker
            _record(seen, current)
            flagged.setdefault(current, REASON_BINARY_MARKER)
            continue
        if current is None:
            continue
        if _BINARY_PATCH_RE.match(line):
            flagged.setdefault(current, REASON_BINARY_PATCH)
            continue
        body = _hunk_body(line)
        if body is not None and _looks_like_ciphertext(body):
            flagged.setdefault(current, REASON_GITCRYPT_MAGIC)


def scan_diff_readability(diff: str) -> DiffReadability:
    """Scan a unified diff for files whose content never reached the reviewer.

    Pure: no filesystem, no network, no git invocation. See ``_scan_into`` for
    the three unreadable shapes this recognises.
    """
    if not diff:
        return DiffReadability()
    seen_files: list[str] = []
    flagged: dict[str, str] = {}
    _scan_into(diff, seen_files, flagged)
    unreadable = sorted(
        (UnreadableFile(path=p, reason=r) for p, r in flagged.items()),
        key=lambda u: u.path,
    )
    return DiffReadability(total_files=len(seen_files), unreadable=unreadable)


# Reasons where the diff hunk itself WAS readable -- the speakers saw the
# change; only the FULL FILE is absent from the exported tree the full-file
# context, symbol check and quote gate read from. Export-ignore is the only
# member today. Rendering must never say "binary or encrypted" or "a human
# who can decrypt" for a reason in this set (Codex review on GRIP#10240,
# PRRT_kwDOQxAegc6-RI8J): those claims are false for it and give the reader
# an unusable remedy -- there is nothing to decrypt.
_CONTENT_READABLE_REASONS = frozenset({REASON_EXPORT_IGNORED})

_CONTENT_HIDDEN_BODY = (
    "> Git showed the council a binary or encrypted blob instead of source "
    "lines for the following, so nothing below is a review of what actually "
    "changed in them. **This verdict is therefore NOT an exogenous "
    "ratification of those files** (`rules/exogenous-anchor-law.md`). Per "
    "CLAUDE.md's AGORA-green rule, absence-of-signal is not a PASS — a "
    "council that reviewed ciphertext is nearer to \"AGORA never ran\" than "
    "to a green. A human who can decrypt these paths must read the change "
    "before treating this PR as reviewed.\n"
    ">\n"
    "> *Why this is a notice and not a red check: git-crypt encryption is "
    "permanent and by design, so an author cannot make the diff readable. "
    "Blocking here would make every PR touching an encrypted path "
    "permanently unmergeable — a gate that cannot be resolved "
    "(`rules/gate-resolution-escape-hatch.md` Invariant 1).*"
)

_EXPORT_IGNORED_BODY = (
    "> The diff hunk for the following WAS visible to the speakers — this is "
    "not an encryption or binary problem. Each one's own .gitattributes "
    "marks it export-ignore, so `git archive` leaves the FULL FILE out of "
    "the tree this review's full-file context, symbol check and quote gate "
    "read from. A concern quoting one of its lines can therefore never be "
    "verified, so it can never genuinely block. **This verdict is therefore "
    "NOT an exogenous ratification of those files** "
    "(`rules/exogenous-anchor-law.md`) — a human should read the full file "
    "directly from the repository before treating this PR as fully "
    "reviewed.\n"
    ">\n"
    "> *Why this is a notice and not a red check: an author cannot "
    "un-export-ignore a file mid-review without a separate commit, so "
    "blocking here would make every PR touching such a file unmergeable "
    "until that happens — the same unresolvable-gate problem Invariant 1 "
    "forbids (`rules/gate-resolution-escape-hatch.md`).*"
)


def _unreadable_scope(n: int, total: int) -> str:
    """'the only changed file' / 'every one of N changed files' / 'N of M
    changed files' -- scoped to ONE group's count against the report's
    total, so a render block's claim always describes the files it is
    actually about, never the whole report when another group also has
    entries. The noun agrees with the total, which here is at least 2: "1 of
    2 changed files", never "1 of 2 changed file" (GRIP#10241 item d)."""
    if n < total:
        return f"{n} of {total} changed files"
    if total == 1:
        return "the only changed file"
    return f"every one of the {total} changed files"


def _partly_unreadable_sentence(n: int, total: int) -> str:
    """The judge-prompt sentence for ``n`` unreadable files of ``total`` when
    the speakers still saw something: another file, or a readable diff hunk.

    GRIP#10241 item (d): the verb agrees with the count, so one export-ignored
    file in a one-file PR reads "The only changed file was unreadable", never
    "1 of 1 changed files were unreadable", and "the rest" is claimed only
    when a rest exists.
    """
    scope = _unreadable_scope(n, total)
    verb = "was" if n == 1 or n == total else "were"
    reviewed = (
        "the rest, plus any diff hunk that was itself readable"
        if n < total else "only the diff hunks that were themselves readable"
    )
    return (
        f"{scope[:1].upper()}{scope[1:]} {verb} unreadable (full file or diff "
        f"hunk, per the reason given). The speakers reviewed {reviewed}."
    )


def _split_by_readability(report: DiffReadability) -> tuple[list[UnreadableFile], list[UnreadableFile]]:
    """``(content_hidden, export_ignored)`` -- the two reason classes every
    render function below treats differently."""
    content_hidden = [u for u in report.unreadable if u.reason not in _CONTENT_READABLE_REASONS]
    export_ignored = [u for u in report.unreadable if u.reason in _CONTENT_READABLE_REASONS]
    return content_hidden, export_ignored


def format_unreadable_note(report: DiffReadability) -> str:
    """The UNREADABLE DIFF block injected into the judge prompt.

    Returns a populated placeholder when nothing was unreadable, so the judge
    prompt always has a filled slot (same contract as the quote/temporal gates).
    """
    if not report.any_unreadable:
        return "(none — every changed file was readable as text)"
    rows = "\n".join(
        f"- UNREADABLE — `{u.path}`: {u.phrase}." for u in report.unreadable
    )
    _content_hidden, export_ignored = _split_by_readability(report)
    scope = (
        "EVERY changed file in this PR was unreadable. The speakers reviewed "
        "NOTHING of the actual change."
        if report.all_unreadable and not export_ignored
        else _partly_unreadable_sentence(len(report.unreadable), report.total_files)
    )
    return f"{scope}\n{rows}"


def _render_unreadable_group(files: list[UnreadableFile], total_files: int, body: str) -> str:
    """One ``:lock:`` notice block for a GROUP of unreadable files sharing
    the same explanation, or empty string if ``files`` is empty."""
    if not files:
        return ""
    rows = "\n".join(f"> - `{u.path}` — {u.phrase}" for u in files)
    scope = _unreadable_scope(len(files), total_files)
    return f"> ### :lock: The council could NOT read {scope}\n>\n{body}\n>\n{rows}\n>\n\n"


def format_unreadable_render_block(report: DiffReadability) -> str:
    """The notice shown in the posted AGORA PR comment.

    Reason-aware (Codex review on GRIP#10240, PRRT_kwDOQxAegc6-RI8J): a
    content-hidden file (binary/ciphertext) and a merely export-ignored one
    fail for different reasons and need different remedies, so each renders
    its OWN block, scoped to its OWN count -- never one block whose fixed
    prose is wrong for one of the two classes.

    Empty string when every file was readable, so callers concatenate freely.
    """
    if not report.any_unreadable:
        return ""
    content_hidden, export_ignored = _split_by_readability(report)
    return (
        _render_unreadable_group(content_hidden, report.total_files, _CONTENT_HIDDEN_BODY)
        + _render_unreadable_group(export_ignored, report.total_files, _EXPORT_IGNORED_BODY)
    )


def _caveat_line(files: list[UnreadableFile], total_files: int, remedy: str) -> str:
    """One verdict-blockquote caveat line for a GROUP, or empty if none."""
    if not files:
        return ""
    scope = _unreadable_scope(len(files), total_files)
    paths = ", ".join(f"`{u.path}`" for u in files)
    return (
        f"> :lock: **NOT a clean ratification — the council could not read "
        f"{scope}** ({paths}). {remedy}\n"
    )


def unreadable_verdict_caveat(report: DiffReadability) -> str:
    """One advisory line appended to the verdict blockquote.

    The verdict block is the thing a reader (or an AGORA-green=merge agent)
    scans first, so the caveat has to live THERE — a notice further down the
    comment does not stop a verdict from reading as a clean ratification.
    Reason-aware (Codex review on GRIP#10240, PRRT_kwDOQxAegc6-RI8J): never
    tells the reader to decrypt a file that was merely export-ignored.
    Empty string when everything was readable.
    """
    if not report.any_unreadable:
        return ""
    content_hidden, export_ignored = _split_by_readability(report)
    return (
        _caveat_line(content_hidden, report.total_files,
                     "Requires a human who can decrypt them; see the notice below.")
        + _caveat_line(export_ignored, report.total_files,
                       "The diff hunk was readable; the full file was not. See the notice below.")
    )
