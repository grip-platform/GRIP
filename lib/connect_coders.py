"""lib/connect_coders.py -- /connect v2's text-only coders, and the safe write of what they return.

V>> 2026-12-13: each module of a team plan (lib/connect_plan.py) goes to one text-only
coder, Fable 5.2 among them. A text-only coder reads only its prompt and returns whole
files, so any strong model can sit there. The trust anchors stay the planner's contract
tests and the per-module review from another vendor. A coder is a seat of the trio's
ladders (lib/ultrathink_trio.LADDER), so a coder whose model fails falls to its next rung.

The Codex seat still runs in Codex's read-only sandbox, which can read files outside the
worktree (GRIP#9154), so a run that seats it needs /connect's --accept-open-reads.

The conductor writes what a coder returns only after these checks pass, with no model:
  - every returned path is one of the module's own files, each returned once, all of them;
  - no path is protected (CI, hooks, gates, rules, settings) or git-crypt;
  - no path, and no folder on the way to it, is a symlink, and no file stands where a
    folder must be, or a folder where the file must be;
  - no file holds a NUL byte or more than MAX_FILE_BYTES.
Two limits, for two things: a coder sees each current file whole or not at all, up to
connect.FILE_LIMIT characters, and may return each file up to MAX_FILE_BYTES bytes.

The write is staged and renamed (write_files), and the writer refuses an unclean path
itself. The guarantees hold against links and misplaced files already in the worktree. They
assume nothing else writes the worktree while the conductor runs: a folder is checked and
then used, so a process racing the conductor could still swap it. On a platform without
O_NOFOLLOW (Windows), the staged file is opened without it.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
from collections import Counter
from itertools import chain
from pathlib import Path
from typing import Callable

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import connect  # noqa: E402
from lib import ultrathink_trio as trio  # noqa: E402

MAX_FILE_BYTES = 200_000
DEFAULT_CODERS = ("fable", "astra", "carbon", "kimi")
_START = re.compile(r"^=== FILE (?P<path>.+?) ===$")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

CODER_CONTRACT = """You are the coder of ONE module of a /connect v2 change. You cannot run tools,
and you see only this prompt. Return the module's files, each in full, exactly like this:

=== FILE <path> ===
<the whole file>
=== END FILE <path> ===

Rules:
- Return every one of these files, and only these: {files}
- Provide {provides} exactly as the contract states, and use {consumes} only through the
  contract's signatures.
- Follow the contract's error_semantics exactly.
- The contract tests below are not yours: never write them. They must pass once every module
  is done.
- Bracketed placeholders such as [PERSON-1] are redaction marks. Never copy one into a file.
- Outside the file blocks, write at most a few lines of notes.

GOAL: {goal}

YOUR MODULE (JSON):
{module}

THE CONTRACT (JSON):
{contract}

CONTRACT TESTS (read only):
{tests}

THE CURRENT CONTENT OF YOUR FILES:
{current}
"""

#: How the repair round's feedback is introduced in a coder's prompt.
_FEEDBACK = ("\nWHAT FAILED IN THE LAST ROUND (the check, the tests or the reviewer). "
             "Fix what is in your files:\n")

#: A mark the redaction shield writes in place of a name: [PERSON-1], or [EMAIL] with no
#: number, as the live shield writes an address (GRIP#10715 review).
_MARK = re.compile(r"\[[A-Z][A-Z_]*(?:-\d+)?\]")


class CoderFailed(RuntimeError):
    """No rung of a coder's seat returned files that passed the checks."""

    def __init__(self, message: str, attempts: list) -> None:
        super().__init__(message)
        self.attempts = list(attempts)


class UnsafeWrite(RuntimeError):
    """A write that a link, or a file or folder in the wrong place, would redirect."""


def assign_coders(modules: list, coders=DEFAULT_CODERS, planner: str = "") -> dict:
    """Module id -> coder seat, in turn. The planner's seat codes only when no other seat is
    offered: the planner wrote the contract tests, so its own code would grade itself."""
    pool = [seat for seat in coders if seat != planner] or list(coders)
    return {module["id"]: pool[index % len(pool)] for index, module in enumerate(modules)}


# --- the prompt -----------------------------------------------------------------------------


def _current_block(worktree: Path, rel: str) -> str:
    """A file as the coder sees it: whole, or a line saying why it is not shown. Never a
    file reached through a link, and never a silent cut (GRIP#10679 review)."""
    blocked = _path_problems(worktree, rel)
    path = worktree / rel
    if blocked:
        return f"--- {rel}: (not read: {blocked[0]})"
    if not path.is_file():
        return f"--- {rel}: (new file)"
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > connect.FILE_LIMIT:
        return f"--- {rel}: (not shown: over {connect.FILE_LIMIT} characters)"
    return f"--- {rel}:\n{text}"


def coder_prompt(plan: dict, module: dict, worktree: Path, feedback: str = "") -> str:
    """One coder's whole view: the goal, its module, the contract, the tests, its files now,
    and in a repair round what failed in the last one."""
    tests = "\n\n".join(f"--- {test['path']}:\n{test['code']}" for test in plan["contract_tests"])
    current = "\n\n".join(_current_block(worktree, connect._clean_path(p)) for p in module["files"])
    return connect._fill(
        CODER_CONTRACT, files=", ".join(module["files"]),
        provides=", ".join(module.get("provides", [])) or "nothing",
        consumes=", ".join(module.get("consumes", [])) or "nothing", goal=plan["goal"],
        module=json.dumps(module, indent=2, ensure_ascii=False),
        contract=json.dumps(plan["contract"], indent=2, ensure_ascii=False),
        tests=tests, current=current) + (f"{_FEEDBACK}{feedback}\n" if feedback else "")


def _marks_in(content: str, marks: set) -> list:
    return sorted(mark for mark in marks if mark in content)


def _mark_problems(files: dict, marks: set) -> list:
    """A file that copies a mark the shield wrote into this prompt. The mark stands for words
    the coder never saw, so the file would carry a hole where they were."""
    return [f"{path} copies the redaction mark {', '.join(found)}"
            for path, content in sorted(files.items()) if (found := _marks_in(content, marks))]


# --- reading the reply ------------------------------------------------------------------------


def parse_files(text: str) -> tuple:
    """(files, problems): every ``=== FILE <path> ===`` block up to its own end line. Only the
    end line that names the same path closes a block, so a file may quote another marker."""
    files: dict = {}
    problems: list = []
    path, body = None, []
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if path is None:
            start = _START.match(bare)
            path, body = (start.group("path"), []) if start else (None, body)
        elif bare == f"=== END FILE {path} ===":
            problems += [f"{path} is returned twice"] if path in files else []
            files[path], path = "".join(body), None
        else:
            body.append(line)
    if path is not None:
        problems.append(f"{path} has no end line, so it may be cut off")
    return files, problems


def _content_problems(rel: str, content: str) -> list:
    problems = [f"{rel} holds a NUL byte"] if "\x00" in content else []
    size = len(content.encode("utf-8"))
    return problems + ([f"{rel} is {size} bytes, over the {MAX_FILE_BYTES}-byte limit"]
                       if size > MAX_FILE_BYTES else [])


def _path_problems(worktree: Path, rel: str) -> list:
    """A symlink at ``rel`` or on the way to it, a file where a folder must be, or a folder
    where the file must be."""
    current, parts = worktree, Path(rel).parts
    for index, part in enumerate(parts):
        current = current / part
        last = index == len(parts) - 1
        if current.is_symlink():
            return [f"{rel} runs through a symlink at {current.relative_to(worktree)}"]
        if current.exists() and current.is_dir() == last:
            kind = "a folder" if last else "a file"
            return [f"{rel} meets {kind} at {current.relative_to(worktree)}"]
    return []


def _listing_problems(files: dict, own: list) -> tuple:
    """(returned, problems): the files by clean path, and every file extra, missing or doubled."""
    spelled = Counter(connect._clean_path(p) or p for p in files)
    returned = {connect._clean_path(p) or p: content for p, content in files.items()}
    problems = [f"{p} is returned twice under two spellings" for p, n in sorted(spelled.items()) if n > 1]
    problems += [f"{p} is not one of this module's files" for p in sorted(set(returned) - set(own))]
    problems += [f"{p} was not returned: return every file of the module in full"
                 for p in own if p not in returned]
    return returned, problems


def check_files(files: dict, module: dict, worktree: Path, *,
                forbidden: Callable = lambda path: False, encrypted=frozenset()) -> list:
    """Every problem that stops the conductor writing these files, with no model."""
    own = sorted({connect._clean_path(p) for p in module["files"]})
    returned, problems = _listing_problems(files, own)
    problems += [f"{p} is a protected path (CI, hooks, gates, rules, settings)" for p in own if forbidden(p)]
    problems += [f"{p} is a git-crypt path" for p in own if p in encrypted]
    problems += list(chain.from_iterable(_content_problems(p, returned[p]) for p in own if p in returned))
    return problems + list(chain.from_iterable(_path_problems(worktree, p) for p in own))


def _size_problems(worktree: Path, rel: str) -> list:
    path = worktree / rel
    if not path.is_file():
        return []
    size = len(path.read_text(encoding="utf-8", errors="replace"))
    return [f"{rel} is {size} characters, over the {connect.FILE_LIMIT} a coder can see whole: "
            "a whole-file reply would drop the rest, so split the module"] if size > connect.FILE_LIMIT else []


def preflight(module: dict, worktree: Path, *, forbidden: Callable = lambda path: False,
              encrypted=frozenset()) -> list:
    """What stops a coder before any file is read or any model is called: a protected or
    git-crypt path, a link or misplaced file on the way, or a file too large to show whole.
    Run first, so nothing outside the worktree can reach a prompt (GRIP#10679 review)."""
    own = sorted({connect._clean_path(p) for p in module["files"]})
    problems = ["a module path leaves the repository"] if "" in own else []
    own = [p for p in own if p]
    problems += [f"{p} is a protected path (CI, hooks, gates, rules, settings)" for p in own if forbidden(p)]
    problems += [f"{p} is a git-crypt path" for p in own if p in encrypted]
    linked = list(chain.from_iterable(_path_problems(worktree, p) for p in own))
    return problems + linked + ([] if linked else list(chain.from_iterable(_size_problems(worktree, p) for p in own)))


# --- writing --------------------------------------------------------------------------------


def _plain_folder(worktree: Path, rel: str) -> Path:
    """The folder ``rel`` goes into, made where missing. Refuses a link or a file on the way."""
    current = worktree
    for part in Path(rel).parent.parts:
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise UnsafeWrite(f"{rel}: {current.relative_to(worktree)} is not a plain folder")
        if not current.exists():
            current.mkdir()
    return current


def _checked_target(worktree: Path, rel: str) -> Path:
    """Where ``rel`` goes. The writer contains itself rather than trusting its caller: a path
    that is not clean and relative never reaches the disk (GRIP#10679 review)."""
    if connect._clean_path(rel) != rel:
        raise UnsafeWrite(f"{rel} is not a clean path inside the worktree")
    target = _plain_folder(worktree, rel) / Path(rel).name
    if target.is_symlink() or target.is_dir():
        raise UnsafeWrite(f"{rel} is a symlink or a folder")
    return target


def _stage(target: Path, content: str) -> Path:
    """The content in a new file beside ``target``, with the target's mode."""
    mode = stat.S_IMODE(target.lstat().st_mode) if target.exists() else 0o644
    staged = target.with_name(f".{target.name}.connect-{os.getpid()}-{secrets.token_hex(4)}")
    handle = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode)
    with os.fdopen(handle, "w", encoding="utf-8", newline="") as out:
        out.write(content)
    os.chmod(staged, mode, follow_symlinks=False)
    return staged


def write_files(worktree: Path, files: dict) -> list:
    """Write files that :func:`check_files` passed, in two phases. Every file is staged beside
    its target first; a failure while staging removes what was staged and leaves every target
    as it was. Then each staged file is renamed over its target: ``os.replace`` swaps the
    folder entry, so a hard link at the target keeps its old content. Returns the paths."""
    staged: list = []
    try:
        for rel in sorted(files):
            target = _checked_target(worktree, rel)
            staged.append((_stage(target, files[rel]), target))
    except BaseException:
        for temporary, _target in staged:
            temporary.unlink(missing_ok=True)
        raise
    for temporary, target in staged:
        os.replace(temporary, target)
    return sorted(files)


# --- one coder ------------------------------------------------------------------------------


def _ask(rung, prompt: str, kinds: dict) -> tuple:
    """(reply, problems) from one rung. A rung that cannot answer is a problem, never a crash,
    and a paid rung runs only on its opt-in (rules/gpt-on-the-subscription-never-credits.md)."""
    if rung.opt_in and os.environ.get(rung.opt_in) != "1":
        return "", [f"{rung.label} is a paid rung: runs only with {rung.opt_in}=1"]
    try:
        text, _served = kinds[rung.transport](rung, prompt)
    except Exception as exc:  # noqa: BLE001 -- any failure falls to the next rung
        return "", [f"{rung.label} did not answer: {type(exc).__name__}: {str(exc)[:200]}"]
    return text, []


def code_module(plan: dict, module: dict, worktree: Path, *, seat: str,
                forbidden: Callable = lambda path: False, encrypted=frozenset(),
                transports=None, feedback: str = "",
                shield: Callable = lambda text: text) -> dict:
    """Ask ``seat`` for the module's files, down its ladder, until a reply passes the checks.

    Returns the files to write, keyed by their clean paths, with every attempt and why it
    failed. Raises :class:`CoderFailed` when no rung passes. Writes nothing itself.
    ``shield`` redacts the prompt before any coder sees it, as the conductor shields every
    prompt it sends out, and a file that copies one of its marks is refused. ``feedback``
    is what failed in the last round. The result names the vendor of the rung that served.
    """
    early = preflight(module, worktree, forbidden=forbidden, encrypted=encrypted)
    if early:
        raise CoderFailed(f"module {module['id']}: refused before any coder was asked",
                          [{"rung": "", "model": "", "problems": early}])
    raw = coder_prompt(plan, module, worktree, feedback)
    prompt = shield(raw)
    # Count, never set difference: the contract's own example is [PERSON-1], the shield's
    # first mark, so a mark counts when the shield added an occurrence of it.
    marks = set(Counter(_MARK.findall(prompt)) - Counter(_MARK.findall(raw)))
    kinds = trio.resolve_transports(transports)
    attempts = []
    for rung in trio.LADDER[seat]:
        text, problems = _ask(rung, prompt, kinds)
        files: dict = {}
        if not problems:
            files, problems = parse_files(text)
            problems += check_files(files, module, worktree, forbidden=forbidden, encrypted=encrypted)
            problems += _mark_problems(files, marks)
        attempts.append({"rung": rung.label, "model": rung.model, "problems": problems})
        if not problems:
            return {"module": module["id"], "seat": seat, "rung": rung.label, "model": rung.model,
                    "vendor": rung.vendor,
                    "files": {connect._clean_path(p): c for p, c in files.items()}, "attempts": attempts}
    raise CoderFailed(f"module {module['id']}: no rung of the {seat} seat returned files that "
                      "pass the checks", attempts)
