"""Collect worktree evidence. This module only reads repositories."""

from concurrent.futures import ThreadPoolExecutor
import os
import subprocess


JUNK = {
    "venv", "__pycache__", ".DS_Store", "node_modules", ".pytest_cache",
    ".tmp-pytest", ".coverage", ".mypy_cache", ".ruff_cache",
}


def _run_git(argv: list[str], cwd: str) -> str:
    result = subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, timeout=30,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git exited {result.returncode}")
    return result.stdout


def _worktrees(listing):
    for block in listing.split("\n\n"):
        lines = block.split("\n")
        if "bare" in lines or not lines[0].startswith("worktree "):
            continue
        branch = None
        for line in lines:
            if line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
        yield lines[0].removeprefix("worktree "), branch


def _scan_one(path, branch, run):
    ahead = int(run(["git", "rev-list", "--count", "origin/main..HEAD"], path))
    unpushed = int(run(["git", "rev-list", "--count", "HEAD", "--not", "--remotes=origin"], path))
    status = run(["git", "status", "--porcelain", "--untracked-files=no"], path)
    dirty = sum(bool(line) for line in status.splitlines())
    others = run(["git", "ls-files", "--others", "--exclude-standard", "-z"], path)
    untracked = 0
    for name in others.split("\0"):
        parts = name.split("/")
        if name and parts[0] != "state" and JUNK.isdisjoint(parts):
            untracked += 1

    if not (ahead or dirty or untracked):
        return None
    folder = os.path.basename(path)
    card_id = f"branch:{branch}" if branch else f"worktree:{folder}"
    title = branch or f"(detached) {folder}"
    return card_id, title, {
        "branch": branch,
        "on_github_ref": unpushed == 0,
        "commits_ahead": ahead,
        "dirty_files": dirty,
        "untracked_files": untracked,
    }


def collect(repo_root, run=None, max_workers=8) -> tuple[list[tuple[str, str, dict]], list[str]]:
    """Return cards and scan errors in listing order. Initial worktree listing failures propagate."""
    if run is None:
        run = _run_git
    listing = run(["git", "worktree", "list", "--porcelain"], str(repo_root))
    cards = []
    errors = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        scans = [
            (path, pool.submit(_scan_one, path, branch, run))
            for path, branch in _worktrees(listing)
        ]
        for path, future in scans:
            try:
                card = future.result()
            except Exception as exc:
                message = str(exc).partition("\n")[0] or type(exc).__name__
                errors.append(f"{os.path.basename(path)}: {message}")
                continue
            if card is not None:
                cards.append(card)
    return cards, errors
