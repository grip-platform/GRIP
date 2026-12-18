#!/usr/bin/env python3
"""
continuation_prompt.py — Generate a continuation prompt for session handoff.

When a session hits the context gate (85%), generates a structured prompt
that can be pasted into a fresh session to resume work seamlessly.

Usage:
    python3 lib/continuation_prompt.py                  # Generate from current state
    python3 lib/continuation_prompt.py --output FILE    # Write to specific file
    python3 lib/continuation_prompt.py --json           # Machine-readable output

Addresses #931: context overflow auto-save with continuation prompt.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from path_encoding import project_dir, project_dir_for_cwd

CLAUDE_DIR = Path(os.environ.get("CLAUDE_DIR", str(Path.home() / ".claude")))
DEFAULT_OUTPUT = CLAUDE_DIR / "cache" / "continuation-prompt.md"


def _get_git_state() -> dict:
    """Get the branch, the recent commits and the count of changed files of the
    repository that holds CLAUDE_DIR. That is the GRIP install. It need not be
    the project of the working folder, which the work brief and the two gh
    calls describe.
    """
    state = {"branch": "unknown", "recent_commits": [], "dirty_files": 0}
    try:
        r = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            cwd=str(CLAUDE_DIR),
        )
        if r.returncode == 0:
            state["branch"] = r.stdout.strip()

        r = subprocess.run(
            ["git", "log", "--oneline", "-5", "--format=%h %s"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            cwd=str(CLAUDE_DIR),
        )
        if r.returncode == 0:
            state["recent_commits"] = [
                line.strip() for line in r.stdout.strip().split("\n") if line.strip()
            ]

        r = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            cwd=str(CLAUDE_DIR),
        )
        if r.returncode == 0:
            state["dirty_files"] = len([
                l for l in r.stdout.strip().split("\n") if l.strip()
            ])
    except Exception:
        pass
    return state


def _get_open_prs() -> list[str]:
    """Get open PRs created in this session."""
    try:
        r = subprocess.run(
            ["gh", "pr", "list", "--author", "@me", "--state", "open",
             "--json", "number,title", "--limit", "5"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        if r.returncode == 0:
            prs = json.loads(r.stdout)
            return [f"#{p['number']}: {p['title']}" for p in prs]
    except Exception:
        pass
    return []


def _get_open_issues() -> list[str]:
    """Get sprint-loop issues for continuation."""
    try:
        r = subprocess.run(
            ["gh", "issue", "list", "--label", "sprint-loop", "--state", "open",
             "--json", "number,title", "--limit", "10"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        if r.returncode == 0:
            issues = json.loads(r.stdout)
            return [f"#{i['number']}: {i['title']}" for i in issues]
    except Exception:
        pass
    return []


def _read_memory_brief(cwd: str | None = None) -> str:
    """Read current work focus from the MEMORY.md of the project in ``cwd``.

    ``cwd`` is the working folder when none is given. The shared encoder names
    the project's folder as Claude Code does (GRIP#6821). A name made by hand
    from '/' and '.' is a full path on Windows, and the join then left
    ``projects/``: the brief came from a stray MEMORY.md beside the install
    folder. With no ``cwd`` the working folder's real path names the folder
    (path_encoding.project_dir_for_cwd): a process that PowerShell starts inside
    a junction gets the junction's path, and the brief was empty (part 23).
    The file is read as UTF-8, which is how it is written. A damaged
    byte is replaced. A working folder, a project folder or a file that is not
    there or cannot be read gives no brief. In each case the continuation
    prompt is still made. Only OSError is caught: the ValueError of
    project_dir marks an error in the code and stays loud.
    """
    try:
        folder = project_dir(cwd, CLAUDE_DIR) if cwd is not None else project_dir_for_cwd(CLAUDE_DIR)
        mem_path = folder / "memory" / "MEMORY.md"
        content = mem_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # Extract just the Current Work section
    lines = content.split("\n")
    in_current = False
    current_work = []
    for line in lines:
        if line.startswith("## Current Work"):
            in_current = True
            continue
        if in_current and line.startswith("## ") and not line.startswith("## Current"):
            break
        if in_current:
            current_work.append(line)
    if current_work:
        return "\n".join(current_work).strip()[:500]
    return ""


def generate_prompt(
    completed: list[str] | None = None,
    remaining: list[str] | None = None,
    next_step: str | None = None,
) -> str:
    """Generate a structured continuation prompt.

    Args:
        completed: List of completed items this session.
        remaining: List of remaining items.
        next_step: Specific next action to take.

    Returns:
        Formatted continuation prompt as a string.
    """
    git = _get_git_state()
    prs = _get_open_prs()
    issues = _get_open_issues()
    memory = _read_memory_brief()

    sections = []
    sections.append("Continue the previous session's work. Context below.\n")

    # Git state
    sections.append(f"## Git State")
    sections.append(f"Branch: `{git['branch']}` | Dirty files: {git['dirty_files']}")
    if git["recent_commits"]:
        sections.append("Recent commits:")
        for c in git["recent_commits"]:
            sections.append(f"  - {c}")

    # Open PRs
    if prs:
        sections.append(f"\n## Open PRs")
        for pr in prs:
            sections.append(f"  - {pr}")

    # Sprint issues
    if issues:
        sections.append(f"\n## Sprint Backlog (open)")
        for iss in issues:
            sections.append(f"  - {iss}")

    # Session progress
    if completed:
        sections.append(f"\n## Completed This Session")
        for item in completed:
            sections.append(f"  - {item}")

    if remaining:
        sections.append(f"\n## Remaining")
        for item in remaining:
            sections.append(f"  - {item}")

    # Current work context from MEMORY.md
    if memory:
        sections.append(f"\n## Current Work Context")
        sections.append(memory)

    # Next step
    if next_step:
        sections.append(f"\n## Next Action")
        sections.append(next_step)

    return "\n".join(sections)


def save_prompt(prompt: str, output_path: Path | None = None) -> Path:
    """Save the continuation prompt to a file, as UTF-8 with its line ends as given.

    With no encoding named, Windows wrote cp1252 and raised on a character
    outside it, such as an arrow in a commit subject. With no newline argument,
    Windows wrote each LF as CRLF.
    """
    path = output_path or DEFAULT_OUTPUT
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(prompt)
    return path


def main(argv: list[str] | None = None) -> None:
    """The script's entry: make the prompt, then save and print it, or print it as JSON.

    The output is made UTF-8 first. On Windows a pipe or a file is in the
    locale's encoding, and a prompt with a character outside that encoding
    stopped the print after the save.
    """
    from _compat import ensure_utf8_stdio

    ensure_utf8_stdio()
    args = sys.argv if argv is None else argv
    as_json = "--json" in args
    output = None
    if "--output" in args:
        idx = args.index("--output")
        if idx + 1 < len(args):
            output = Path(args[idx + 1])

    prompt = generate_prompt()

    if as_json:
        print(json.dumps({"prompt": prompt, "path": str(output or DEFAULT_OUTPUT)}))
    else:
        path = save_prompt(prompt, output)
        print(f"Continuation prompt saved to: {path}")
        print("---")
        print(prompt)


if __name__ == "__main__":
    main()
