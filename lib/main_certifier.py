"""lib/main_certifier.py: did each commit on main come through GRIP's merge rules?

GitHub's free plan gives a private repository no branch protection and no
rulesets (https://github.com/grip-platform/GRIP/issues/10405), so GitHub
accepts any merge or push from any account with write access. Every merge rule
GRIP has is enforced only by GRIP's own tools, and only when a merge goes
through them. This module checks the result instead of the doors: for each
first-parent commit on main it reads the evidence as it stood when the commit
landed, and gives one of three answers.

* CERTIFIED: merged from a pull request that met the merge sweep's terms at the
  moment it merged.
* AUTOMATION: one of the two bot jobs on the allowlist below, each held to its
  own paths.
* UNCERTIFIED: anything else, with every reason that applies.

The rules are reused, not restated. The verdict comes from
lib/agora_verdict_router.genuine_verdict_for_sha, the seat count from
lib/merge_yourself._seats_for_head, and the mergeable verdicts, required checks
and Codex logins from lib/merge_yourself. The one number restated is the quorum
of two, because lib/merge_yourself.py keeps it as a literal; a test holds the
two equal. What is new is the clock: evidence counts only if it existed when
the pull request merged, so a verdict posted after the merge, or a check that
finished after it, does not count.

The halves are kept apart so that every rule has a test without the network.
``normalise`` and ``classify`` are pure; ``Reader`` (gh) and ``Mainline`` (git)
are the only I/O; ``watch`` and ``main`` drive them, and ``bin/grip-main-watch``
is the entry point.

Batch limits are handled by which way they can fail. A limit that could hide a
bad merge (comments, review threads) is read in full, page by page. A limit
that could only flag a good one (linked pull requests, check runs) says so in
its reason. Measured on the newest 100 commits on main: one linked pull request
each, and 20 check runs on a merged head, against limits of 5 and 100.

--watch leaves a merge younger than MIN_AGE_SECONDS for the next run, because
GitHub can take a moment to link a fresh merge commit to its pull request, and
an unlinked commit would read as a direct push.

Known limits: Codex threads are read as they stand now, because GitHub records
no time for a thread's resolution, so a thread left open at the merge and
resolved later is not caught. The bot-author check trusts the Actions bot, not
AGORA's own run (GRIP#10372). And the genome allowlist trusts a commit's own
author, message and paths, which anyone with write access can set, so a hand-made
push confined to data/genomes/ would read as AUTOMATION; it is still printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import chain, takewhile
from pathlib import Path

try:
    from lib.agora_verdict_router import genuine_verdict_for_sha
    from lib.merge_yourself import (CODEX_LOGINS, MERGEABLE_VERDICTS, _required_checks,
                                    _seats_for_head)
except ImportError:  # run as a script, with lib/ first on the path
    from agora_verdict_router import genuine_verdict_for_sha
    from merge_yourself import CODEX_LOGINS, MERGEABLE_VERDICTS, _required_checks, _seats_for_head

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "grip-platform/GRIP"
DEFAULT_LAST = 20
BATCH = 8
GH_TIMEOUT = 180
GIT_TIMEOUT = 60
#: A merge younger than this is left for the next --watch run, because GitHub
#: can take a moment to link a fresh merge commit to its pull request, and an
#: unlinked commit reads as a direct push.
MIN_AGE_SECONDS = 300
PLAN_URL = "https://github.com/grip-platform/GRIP/issues/10405"
#: The seat quorum. lib/merge_yourself.py writes it as the literal in
#: `if seats < 2:`; tests/test_main_certifier.py fails when the two differ.
QUORUM = 2

CERTIFIED, AUTOMATION, UNCERTIFIED = "CERTIFIED", "AUTOMATION", "UNCERTIFIED"
EXIT_CLEAN, EXIT_UNCERTIFIED, EXIT_UNREAD = 0, 1, 2
ISSUE_MARKER = "<!-- grip-main-watch: {sha} -->"

#: The allowlist: two bot jobs that land on main without AGORA, each held to its
#: own paths. .github/workflows/changelog-update.yml opens and merges its pull
#: request as the grip-bot App. It can also stage README.md and
#: rules/system-capabilities.md; a pull request that touches either is NOT on
#: the allowlist, because one is public and the other is loaded every session.
CHANGELOG_BOT = "grip-bot[bot]"
CHANGELOG_FILES = ("CHANGELOG.md",)
#: .github/workflows/genome-breed.yml commits as this identity and pushes
#: straight to main. A commit can claim any author, so the job is also held to
#: its commit message and to data/genomes/.
GENOME_AUTHOR = ("github-actions[bot]", "github-actions[bot]@users.noreply.github.com")
GENOME_HEADLINE = "chore(genome): auto-breed"
GENOME_PREFIX = "data/genomes/"

_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ISSUE_URL_RE = re.compile(r"/issues/(\d+)\s*$")

_COMMIT_FIELDS = """... on Commit {
  oid messageHeadline author { name email }
  associatedPullRequests(first: 5) { totalCount nodes {
    number mergedAt headRefOid author { __typename login } mergeCommit { oid }
    files(first: 100) { totalCount nodes { path } }
    comments(last: 50) { totalCount nodes { author { __typename login } createdAt body } }
    reviewThreads(first: 100) { totalCount nodes { isResolved comments(first: 1) { nodes { author { __typename login } } } } }
    commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100) { totalCount nodes {
      __typename ... on CheckRun { name conclusion completedAt } } } } } } }
  } }
}"""
#: Every review thread of one pull request, for the rare one with more than a
#: batch holds; an unread Codex thread must never read as a resolved one.
_THREADS_QUERY = """query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $endCursor) { pageInfo { hasNextPage endCursor }
      nodes { isResolved comments(first: 1) { nodes { author { __typename login } } } } } } } }"""


class ReadError(RuntimeError):
    """GitHub or git could not answer. Never read as "nothing wrong"."""


@dataclass(frozen=True)
class Finding:
    sha: str
    kind: str
    pr: int | None
    headline: str
    reasons: tuple[str, ...] = ()


# ---------------------------------------------------------------- pure: shape


def _nodes(connection: dict | None) -> list:
    return list((connection or {}).get("nodes") or [])


def _rest_login(author: dict | None) -> str:
    """GraphQL names a bot without the ``[bot]`` suffix that the REST API, and so
    lib/agora_verdict_router, uses. Unmapped, no bot comment would ever count."""
    author = author or {}
    login = author.get("login") or ""
    return f"{login}[bot]" if login and author.get("__typename") == "Bot" else login


def _comment(node: dict) -> dict:
    return {"user": {"login": _rest_login(node.get("author"))},
            "created_at": node.get("createdAt") or "", "body": node.get("body") or ""}


def _thread(node: dict) -> dict:
    first = (_nodes(node.get("comments")) or [{}])[0]
    return {"resolved": bool(node.get("isResolved")), "author": _rest_login(first.get("author"))}


def _check(node: dict) -> dict:
    return {"name": node.get("name") or "", "conclusion": str(node.get("conclusion") or "").upper(),
            "completed_at": node.get("completedAt") or ""}


def _head_checks(pr: dict) -> tuple[list[dict] | None, int]:
    """The check runs on the pull request's final head, and on nothing else, with
    how many of the head's checks the batch left unread. None when GitHub gave
    the checks of some other commit, so none of them can stand for the head."""
    last = (_nodes(pr.get("commits")) or [{}])[0].get("commit") or {}
    if not last.get("oid") or last.get("oid") != pr.get("headRefOid"):
        return None, 0
    contexts = (last.get("statusCheckRollup") or {}).get("contexts") or {}
    nodes = _nodes(contexts)
    runs = [_check(n) for n in nodes if n.get("__typename") == "CheckRun"]
    return runs, max(0, (contexts.get("totalCount") or 0) - len(nodes))


def _normalise_pr(pr: dict) -> dict:
    comments, files, threads = pr.get("comments") or {}, pr.get("files") or {}, pr.get("reviewThreads") or {}
    checks, checks_unread = _head_checks(pr)
    return {
        "number": pr.get("number"), "merged_at": pr.get("mergedAt") or "",
        "head": pr.get("headRefOid") or "", "author": _rest_login(pr.get("author")),
        "files": [n.get("path") or "" for n in _nodes(files)], "files_total": files.get("totalCount", 0),
        "comments": [_comment(n) for n in _nodes(comments)],
        "comments_total": comments.get("totalCount", 0),
        "threads": [_thread(n) for n in _nodes(threads)], "threads_total": threads.get("totalCount", 0),
        "checks": checks or [], "checks_unread": checks_unread, "checks_on_head": checks is not None,
    }


def normalise(node: dict) -> dict:
    """One commit's GraphQL node, as the plain evidence ``classify`` reads. A
    pull request counts only if it merged AS this commit. A merged pull request
    that carried the commit but merged as another one (a rebase merge) is kept
    as ``carried_by``, so the report can name it."""
    sha = node.get("oid") or ""
    linked = node.get("associatedPullRequests") or {}
    prs = _nodes(linked)
    merged = [p for p in prs if (p.get("mergeCommit") or {}).get("oid") == sha]
    carried = [p.get("number") for p in prs if p.get("mergedAt")] if not merged else []
    author = node.get("author") or {}
    return {"sha": sha, "headline": node.get("messageHeadline") or "",
            "author": (author.get("name") or "", author.get("email") or ""),
            "pr": _normalise_pr(merged[0]) if merged else None, "files": None,
            "carried_by": carried[0] if carried else None,
            "prs_unread": max(0, (linked.get("totalCount") or 0) - len(prs))}


# ---------------------------------------------------------------- pure: rules


def _words(token: str) -> str:
    return token.replace("_", " ")


def _at(stamp: str) -> datetime | None:
    """A GitHub timestamp as an aware datetime, or None when it has none or it
    cannot be read. Compared as times, not strings, so a fraction of a second or
    an offset other than Z cannot reorder evidence around the merge."""
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _before(stamp: str, merged: datetime | None) -> bool:
    """Did this evidence exist when the pull request merged? Evidence with no
    readable time never counts."""
    moment = _at(stamp)
    return moment is not None and merged is not None and moment <= merged


def _after(stamp: str, merged: datetime | None) -> bool:
    moment = _at(stamp)
    return moment is not None and merged is not None and moment > merged


def _verdict_reason(pr: dict, before: list[dict]) -> str:
    head = pr["head"]
    verdict = genuine_verdict_for_sha(before, head)
    if verdict is None:
        merged = _at(pr["merged_at"])
        late = genuine_verdict_for_sha([c for c in pr["comments"] if _after(c["created_at"], merged)], head)
        if late:
            return f"AGORA's {_words(late)} on its final head came only after the merge, which does not count"
        return "no AGORA verdict on its final head before the merge"
    if verdict not in MERGEABLE_VERDICTS:
        return f"AGORA's verdict on its final head was {_words(verdict)}"
    seats = _seats_for_head(before, head)
    return f"only {seats} AGORA seat(s) sat, below the quorum of {QUORUM}" if seats < QUORUM else ""


def _check_detail(name: str, pr: dict, done: list[dict]) -> str:
    ran = [c for c in pr["checks"] if c["name"] == name]
    finished = [c for c in done if c["name"] == name]
    if not pr["checks_on_head"]:
        return f"{name} could not be read: GitHub gave the checks of a commit other than its final head"
    if not ran and pr["checks_unread"]:
        return f"{name} was not among the checks read on its final head ({pr['checks_unread']} left unread)"
    if not ran:
        return f"{name} never ran on its final head"
    if not finished:
        return f"{name} had not finished when it merged"
    return f"{name} was {finished[-1]['conclusion'] or 'not green'} when it merged"


def _check_reasons(pr: dict) -> list[str]:
    merged = _at(pr["merged_at"])
    done = sorted((c for c in pr["checks"] if _before(c["completed_at"], merged)),
                  key=lambda c: _at(c["completed_at"]))
    return [_check_detail(name, pr, done) for name in _required_checks(done)]


def _codex_reason(pr: dict) -> str:
    still_open = sum(1 for t in pr["threads"] if not t["resolved"] and t["author"] in CODEX_LOGINS)
    return f"{still_open} Codex review thread(s) still unresolved" if still_open else ""


def pr_reasons(pr: dict) -> list[str]:
    """Every merge rule the pull request missed at the moment it merged."""
    merged = _at(pr["merged_at"])
    before = sorted((c for c in pr["comments"] if _before(c["created_at"], merged)),
                    key=lambda c: _at(c["created_at"]))
    found = [_verdict_reason(pr, before), *_check_reasons(pr), _codex_reason(pr)]
    return [reason for reason in found if reason]


def _changelog_job(pr: dict) -> bool:
    return (pr["author"] == CHANGELOG_BOT and pr["files_total"] == len(CHANGELOG_FILES)
            and tuple(pr["files"]) == CHANGELOG_FILES)


def _genome_job(ev: dict) -> bool:
    files = ev.get("files") or []
    return (tuple(ev["author"]) == GENOME_AUTHOR and ev["headline"].startswith(GENOME_HEADLINE)
            and bool(files) and all(path.startswith(GENOME_PREFIX) for path in files))


def _not_merged_as_itself(ev: dict) -> Finding:
    """A commit no pull request merged as: the genome job, an earlier commit of
    a rebase merge, or a direct push. A rebase merge is held for a person rather
    than judged by its pull request, because only the commit it merged as
    carries that pull request's evidence; that commit is checked on its own."""
    base = {"sha": ev["sha"], "headline": ev["headline"]}
    carrier = ev.get("carried_by")
    if _genome_job(ev):
        return Finding(kind=AUTOMATION, pr=None, reasons=("genome-breed push, data/genomes/ only",), **base)
    if carrier:
        return Finding(kind=UNCERTIFIED, pr=carrier, reasons=(
            f"not merged as itself: #{carrier} carried it but merged as a later commit (a rebase merge), "
            f"so read #{carrier} and the commit it merged as",), **base)
    if ev.get("prs_unread"):
        return Finding(kind=UNCERTIFIED, pr=None, reasons=(
            f"none of the pull requests read merged as it, and GitHub links {ev['prs_unread']} more "
            f"than one read holds, so check them by hand",), **base)
    return Finding(kind=UNCERTIFIED, pr=None, reasons=("pushed to main directly, not merged from a pull request",),
                   **base)


def classify(ev: dict) -> Finding:
    """CERTIFIED, AUTOMATION or UNCERTIFIED for one commit's evidence."""
    pr = ev.get("pr")
    if pr is None:
        return _not_merged_as_itself(ev)
    base = {"sha": ev["sha"], "headline": ev["headline"], "pr": pr["number"]}
    if _changelog_job(pr):
        return Finding(kind=AUTOMATION, reasons=("changelog update by the grip-bot App, CHANGELOG.md only",),
                       **base)
    reasons = tuple(pr_reasons(pr))
    return Finding(kind=UNCERTIFIED if reasons else CERTIFIED, reasons=reasons, **base)


# ---------------------------------------------------------------- I/O: gh


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class Reader:
    """The gh half: batched GraphQL, plus a REST read where a batch could not
    hold everything."""

    def __init__(self, repo: str = DEFAULT_REPO, run=subprocess.run, batch: int = BATCH):
        if not _REPO_RE.match(repo):
            raise ValueError(f"not an owner/name repository: {repo!r}")
        self.repo, self.run, self.batch = repo, run, batch
        self.owner, self.name = repo.split("/", 1)

    def gh(self, args: list[str]) -> str:
        try:
            out = self.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                           timeout=GH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise ReadError(f"gh did not answer: {exc}") from exc
        if out.returncode != 0:
            first = (out.stderr or "").strip().splitlines()[:1]
            raise ReadError(f"gh exited {out.returncode}: {first[0] if first else 'no message'}")
        return out.stdout

    def _query(self, shas: list[str]) -> list[dict]:
        parts = " ".join(f'c{i}: object(oid: "{sha}") {{ {_COMMIT_FIELDS} }}' for i, sha in enumerate(shas))
        query = f'query {{ repository(owner: "{self.owner}", name: "{self.name}") {{ {parts} }} }}'
        try:
            data = json.loads(self.gh(["api", "graphql", "-f", f"query={query}"]))
        except ValueError as exc:
            raise ReadError(f"GitHub's answer was not JSON: {exc}") from exc
        if data.get("errors"):
            raise ReadError(f"GitHub refused the query: {data['errors'][0].get('message', 'no message')}")
        repo = (data.get("data") or {}).get("repository") or {}
        nodes = [repo.get(f"c{i}") for i in range(len(shas))]
        if any(node is None for node in nodes):
            raise ReadError("GitHub did not return every commit asked for")
        unlinked = [str(node.get("oid") or "?")[:9] for node in nodes
                    if not isinstance(node.get("associatedPullRequests"), dict)]
        if unlinked:
            raise ReadError(f"GitHub did not say which pull request brought in {unlinked[0]}")
        return nodes

    def _ndjson(self, args: list[str], what: str) -> list[dict]:
        raw = self.gh(args)
        try:
            return [json.loads(line) for line in raw.splitlines() if line.strip()]
        except ValueError as exc:
            raise ReadError(f"{what} was not JSON: {exc}") from exc

    def _all_comments(self, number: int) -> list[dict]:
        return self._ndjson(["api", f"repos/{self.repo}/issues/{number}/comments", "--paginate",
                             "--jq", ".[] | {user: {login: .user.login}, created_at, body}"],
                            f"the comments of #{number}")

    def _all_threads(self, number: int) -> list[dict]:
        nodes = self._ndjson(["api", "graphql", "--paginate", "-f", f"owner={self.owner}", "-f", f"name={self.name}",
                              "-F", f"number={number}", "-f", f"query={_THREADS_QUERY}",
                              "--jq", ".data.repository.pullRequest.reviewThreads.nodes[]"],
                             f"the review threads of #{number}")
        return [_thread(node) for node in nodes]

    def _push_files(self, sha: str) -> list[str]:
        raw = self.gh(["api", f"repos/{self.repo}/commits/{sha}", "--paginate", "--jq", ".files[].filename"])
        return [line for line in raw.splitlines() if line]

    def _complete(self, ev: dict) -> dict:
        """Read what a batch could not hold: every comment and every review
        thread of a busy pull request, and the files of a push that claims to be
        the genome job."""
        pr = ev["pr"]
        if pr is not None and pr["comments_total"] > len(pr["comments"]):
            pr["comments"] = self._all_comments(pr["number"])
        if pr is not None and pr["threads_total"] > len(pr["threads"]):
            pr["threads"] = self._all_threads(pr["number"])
        if pr is None and tuple(ev["author"]) == GENOME_AUTHOR:
            ev["files"] = self._push_files(ev["sha"])
        return ev

    def evidence(self, shas: list[str]) -> list[dict]:
        """One evidence dict per SHA, in the order given."""
        bad = [sha for sha in shas if not _SHA_RE.match(sha)]
        if bad:
            raise ValueError(f"not a full commit SHA: {bad[0]!r}")
        nodes = chain.from_iterable(self._query(chunk) for chunk in _chunks(shas, self.batch))
        return [self._complete(normalise(node)) for node in nodes]


class Issues:
    """One issue per uncertified commit, and never two: the state file remembers
    each one opened, and a search for the commit catches one opened from
    another machine (GitHub's search can lag a minute behind a new issue)."""

    def __init__(self, reader: Reader):
        self.reader = reader

    def _existing(self, sha: str) -> int | None:
        raw = self.reader.gh(["issue", "list", "-R", self.reader.repo, "--state", "all", "--limit", "20",
                              "--search", f"{sha} in:body", "--json", "number,body"])
        try:
            found = json.loads(raw or "[]")
        except ValueError as exc:
            raise ReadError(f"the issue search was not JSON: {exc}") from exc
        marker = ISSUE_MARKER.format(sha=sha)
        return next((item["number"] for item in found if marker in (item.get("body") or "")), None)

    def _open(self, finding: Finding) -> int:
        url = self.reader.gh(["issue", "create", "-R", self.reader.repo, "--title", issue_title(finding, self.reader.name),
                              "--body", issue_body(finding, self.reader.name)])
        match = _ISSUE_URL_RE.search(url.strip())
        if not match:
            raise ReadError(f"gh did not say which issue it opened: {url.strip()[:120]!r}")
        return int(match.group(1))

    def ensure(self, finding: Finding, opened: dict) -> tuple[int, bool]:
        """(issue number, whether this call opened it)."""
        if finding.sha in opened:
            return int(opened[finding.sha]), False
        number = self._existing(finding.sha)
        if number is not None:
            return number, False
        return self._open(finding), True


def _pr_label(finding: Finding, repo_name: str) -> str:
    return f"{repo_name}#{finding.pr}" if finding.pr else "direct push"


def issue_title(finding: Finding, repo_name: str) -> str:
    return f"Unchecked commit on main: {finding.sha[:9]} ({_pr_label(finding, repo_name)})"


def _code_span(text: str) -> str:
    """Inline code, so an @name in a commit title notifies no one."""
    return "`" + text.replace("`", "'") + "`"


def issue_body(finding: Finding, repo_name: str) -> str:
    pr = _pr_label(finding, repo_name) if finding.pr else "none: it was pushed to main directly"
    reasons = "\n".join(f"- {reason}" for reason in finding.reasons)
    return (f"`bin/grip-main-watch` found a commit on `main` that did not come through GRIP's merge rules "
            f"({PLAN_URL}). GitHub's free plan cannot refuse such a merge, so nothing stopped it.\n\n"
            f"- Commit: {finding.sha}\n- Pull request: {pr}\n- Title: {_code_span(finding.headline)}\n\n"
            f"What was missing when it landed:\n\n{reasons}\n\n"
            f"Read the change, then revert it or say here why it may stay.\n\n"
            f"{ISSUE_MARKER.format(sha=finding.sha)}\n")


# ---------------------------------------------------------------- I/O: git


class Mainline:
    """The git half: first-parent commits on the fetched main, oldest first."""

    def __init__(self, root: Path, run=subprocess.run, ref: str = "origin/main"):
        self.root, self.run, self.ref = Path(root), run, ref

    def _git(self, args: list[str], ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
        try:
            out = self.run(["git", "-C", str(self.root), *args], capture_output=True, text=True,
                           encoding="utf-8", timeout=GIT_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise ReadError(f"git did not answer: {exc}") from exc
        if out.returncode not in ok:
            first = (out.stderr or "").strip().splitlines()[:1]
            raise ReadError(f"git {args[0]} exited {out.returncode}: {first[0] if first else 'no message'}")
        return out

    def fetch(self) -> None:
        self._git(["fetch", "-q", "origin", "main"])

    def tip(self) -> str:
        return self._git(["rev-parse", "--verify", self.ref]).stdout.strip()

    def resolve(self, rev: str) -> str:
        out = self._git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], ok=(0, 1))
        if out.returncode != 0 or not out.stdout.strip():
            raise ReadError(f"not a commit here: {rev!r}")
        return out.stdout.strip()

    @staticmethod
    def _full_sha(sha: str) -> str:
        """Only a full commit SHA reaches git as a revision, so nothing read
        from a file can be taken for an option."""
        if not _SHA_RE.match(str(sha)):
            raise ReadError(f"not a full commit SHA: {str(sha)[:60]!r}")
        return sha

    def is_ancestor(self, older: str, newer: str) -> bool:
        args = ["merge-base", "--is-ancestor", self._full_sha(older), self._full_sha(newer)]
        return self._git(args, ok=(0, 1)).returncode == 0

    def first_parents(self, *, since: str | None = None, last: int | None = None) -> list[tuple[str, int]]:
        """(sha, commit time) pairs, oldest first."""
        args = ["log", "--first-parent", "--format=%H %ct"]
        if last is not None:
            args += ["-n", str(last)]
        args += ["--end-of-options", f"{self._full_sha(since)}..{self.ref}" if since else self.ref]
        pairs = [line.split() for line in self._git(args).stdout.splitlines() if line.strip()]
        return [(sha, int(stamp)) for sha, stamp in reversed(pairs)]


# ---------------------------------------------------------------- driving


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state(path: Path) -> dict:
    """The watch state. A missing file is a first run; a corrupt one is a read
    failure, never a silent new baseline that would skip unchecked commits."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ReadError(f"the watch state {path} could not be read: {exc}") from exc
    if not isinstance(data, dict):
        raise ReadError(f"the watch state {path} is not a JSON object")
    return data


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".main-watch-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _describe(finding: Finding, repo_name: str) -> list[str]:
    lines = [f"{finding.kind:<11} {finding.sha[:9]}  {_pr_label(finding, repo_name):<12} {finding.headline[:70]}"]
    return lines + [f"            - {reason}" for reason in finding.reasons]


def _tally(findings: list[Finding]) -> str:
    counts = {kind: sum(1 for f in findings if f.kind == kind) for kind in (CERTIFIED, AUTOMATION, UNCERTIFIED)}
    return (f"checked {len(findings)} commit(s) on main: {counts[CERTIFIED]} certified, "
            f"{counts[AUTOMATION]} automation, {counts[UNCERTIFIED]} uncertified")


def _exit_for(findings: list[Finding]) -> int:
    return EXIT_UNCERTIFIED if any(f.kind == UNCERTIFIED for f in findings) else EXIT_CLEAN


def report(findings: list[Finding], repo_name: str, *, as_json: bool, out) -> int:
    if as_json:
        print(json.dumps([asdict(f) for f in findings], indent=2), file=out)
        return _exit_for(findings)
    print(_tally(findings), file=out)
    for finding in findings:
        if finding.kind != CERTIFIED:
            print("\n".join(_describe(finding, repo_name)), file=out)
    return _exit_for(findings)


def _baseline(state_path: Path, state: dict, tip: str, out) -> int:
    save_state(state_path, {**state, "last_checked": tip, "baselined_at": _now()})
    print(f"baseline set at {tip[:9]}: --watch never checks the history before it", file=out)
    return EXIT_CLEAN


def _record(finding: Finding, state: dict, issues: Issues | None, repo_name: str, out) -> dict:
    """Print one finding, open its issue when asked, and return the new state."""
    if finding.kind != CERTIFIED:
        print("\n".join(_describe(finding, repo_name)), file=out)
    opened = dict(state.get("issues") or {})
    if issues is not None and finding.kind == UNCERTIFIED:
        number, created = issues.ensure(finding, opened)
        opened[finding.sha] = number
        print(f"            issue #{number} {'opened' if created else 'already open'}", file=out)
    return {**state, "issues": opened, "last_checked": finding.sha}


#: A --watch lock older than this was left by a run that died, and is taken over.
LOCK_MAX_AGE_SECONDS = 3600


class WatchLock:
    """One --watch at a time, so two runs can never open the same issue twice
    while GitHub's search still lags. A directory, because making one is atomic
    on every platform GRIP runs on, holding a token that names its owner.

    A lock older than an hour was left by a run that died. It is moved aside by a
    rename, which only one run can win, and only then taken. A run releases the
    lock only while its own token is still in it, so a run that outlived its lock
    never removes the next run's."""

    def __init__(self, state_path: Path, clock=time.time):
        self.path, self.clock = state_path.with_name(state_path.name + ".lock"), clock
        self.token = f"{os.getpid()}-{time.time_ns()}"

    def _take(self) -> bool:
        try:
            os.mkdir(self.path)
        except FileExistsError:
            return False
        (self.path / "owner").write_text(self.token, encoding="utf-8")
        return True

    def _clear_stale(self) -> None:
        try:
            age = self.clock() - self.path.stat().st_mtime
        except FileNotFoundError:
            return
        if age < LOCK_MAX_AGE_SECONDS:
            raise ReadError(f"another --watch run holds {self.path} ({int(age)} s old)")
        aside = self.path.with_name(f"{self.path.name}.stale-{self.token}")
        try:
            os.rename(self.path, aside)
        except FileNotFoundError:
            return
        shutil.rmtree(aside, ignore_errors=True)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._take():
            self._clear_stale()
            if not self._take():
                raise ReadError(f"another --watch run took {self.path} first")
        return self

    def __exit__(self, *_exc) -> bool:
        owner = self.path / "owner"
        try:
            if owner.read_text(encoding="utf-8") == self.token:
                owner.unlink()
                os.rmdir(self.path)
        except OSError:  # already gone, or taken over after this run went stale
            pass
        return False


def watch(mainline: Mainline, reader: Reader, state_path: Path, *, issues: Issues | None = None,
          rebaseline: bool = False, clock=time.time, out=None) -> int:
    """Check every first-parent commit on main since the last run, oldest first,
    holding the watch lock throughout."""
    with WatchLock(state_path, clock):
        return _watch(mainline, reader, state_path, issues=issues, rebaseline=rebaseline, clock=clock, out=out)


def _watch(mainline: Mainline, reader: Reader, state_path: Path, *, issues: Issues | None,
           rebaseline: bool, clock, out) -> int:
    """The first run, and --rebaseline, only set the baseline: history is never
    back-filled. The state advances one commit at a time, so a failure part way
    leaves every later commit for the next run and opens no issue twice."""
    state = load_state(state_path)
    tip = mainline.tip()
    if rebaseline or not state.get("last_checked"):
        return _baseline(state_path, state, tip, out)
    last = state["last_checked"]
    if not mainline.is_ancestor(last, tip):
        print(f"the last checked commit {last[:9]} is no longer on main, so main was rewritten; "
              f"nothing checked. Read main's history, then run --watch --rebaseline", file=out)
        return EXIT_UNREAD
    pairs = mainline.first_parents(since=last)
    ready = [sha for sha, stamp in takewhile(lambda p: clock() - p[1] >= MIN_AGE_SECONDS, pairs)]
    findings = [classify(ev) for ev in reader.evidence(ready)]
    for finding in findings:
        state = _record(finding, state, issues, reader.name, out)
        save_state(state_path, state)
    waiting = len(pairs) - len(ready)
    print(_tally(findings) + (f"; {waiting} newer than {MIN_AGE_SECONDS} s left for the next run" if waiting else ""),
          file=out)
    return _exit_for(findings)


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grip-main-watch",
        description="Check whether each commit on main came through GRIP's merge rules (GRIP#10405). "
                    "Exit 0: none uncertified. Exit 1: at least one uncertified. Exit 2: could not read.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--last", type=_positive, metavar="N", help=f"report the newest N commits (default {DEFAULT_LAST})")
    mode.add_argument("--since", metavar="REV", help="report every commit on main after REV")
    mode.add_argument("--watch", action="store_true", help="check the commits since the last --watch run")
    parser.add_argument("--issue", action="store_true", help="with --watch: open one issue per uncertified commit")
    parser.add_argument("--rebaseline", action="store_true", help="with --watch: set the baseline to main's tip")
    parser.add_argument("--json", action="store_true", help="with --last or --since: print JSON")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="owner/name on GitHub")
    parser.add_argument("--repo-dir", default=str(ROOT), help="the local clone to read main from")
    parser.add_argument("--state", help="the --watch state file (default state/main-watch.json in --repo-dir)")
    parser.add_argument("--no-fetch", action="store_true", help="read the last fetched origin/main")
    return parser


def _usage_errors(args) -> str:
    if not _REPO_RE.match(args.repo):
        return f"--repo must be owner/name, not {args.repo!r}"
    if (args.issue or args.rebaseline) and not args.watch:
        return "--issue and --rebaseline work only with --watch"
    if args.json and args.watch:
        return "--json works only with --last or --since"
    return ""


def _run(args, run, out) -> int:
    mainline, reader = Mainline(Path(args.repo_dir), run), Reader(args.repo, run)
    if not args.no_fetch:
        mainline.fetch()
    if args.watch:
        state = Path(args.state) if args.state else Path(args.repo_dir) / "state" / "main-watch.json"
        return watch(mainline, reader, state, issues=Issues(reader) if args.issue else None,
                     rebaseline=args.rebaseline, out=out)
    if args.since:
        pairs = mainline.first_parents(since=mainline.resolve(args.since))
    else:
        pairs = mainline.first_parents(last=args.last or DEFAULT_LAST)
    findings = [classify(ev) for ev in reader.evidence([sha for sha, _ in pairs])]
    return report(findings, reader.name, as_json=args.json, out=out)


def main(argv: list[str] | None = None, *, run=subprocess.run, out=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    problem = _usage_errors(args)
    if problem:
        parser.error(problem)
    try:
        return _run(args, run, out)
    except ReadError as exc:
        print(f"grip-main-watch: could not read, so nothing is known to be fine: {exc}", file=sys.stderr)
        return EXIT_UNREAD
    except Exception as exc:  # a crash must exit 2, never the 1 that means "uncertified found"
        print(f"grip-main-watch: failed, so nothing is known to be fine: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return EXIT_UNREAD


if __name__ == "__main__":
    sys.exit(main())
