"""The issue watch: new comments on the GitHub issues the operator named.

Some work happens in a GitHub issue and not on a mailing list. This source reads
the comments of each issue in ``issue_watch.issues`` through ``gh api`` and the
CLI's existing login: one call an issue a tick, and one more the first time, for
the issue's title. A comment by anyone but the operator alerts at once, and its
line opens with the issue's label. The operator is the gh login's own account,
read once and cached in the slice, plus ``github.operator_logins`` from the
gitignored local config.

The first run for an issue records the comments that are there and alerts on
none of them. After that each call asks only for comments changed since the last
one seen, so a quiet issue costs one small answer. GitHub's ``since`` includes
the named second (measured 2026-12-15), so a comment in the same second as the
mark is read again and never missed, and the seen ids stop a second alert. One
read takes at most
``MAX_PAGES`` pages of ``PER_PAGE`` comments. An issue with that many comments
or more in one read is reported as failed and is not watched, because its newest
comment is then unknown. A config entry without a repository or a whole issue
number, or with a label that is not text, is dropped, and the tick's log counts
the dropped entries.

The comments of the last ``window_days`` days (7 unless the config says
otherwise), ``DIGEST_CAP`` at most, are kept in the slice's ``digest``: repository,
number, title, author ("you" for the operator), date, the opening characters and
the label. An older comment leaves the digest and stays recorded as seen. The ``ietf-list-monitor`` agent reads that digest with Read as its
only tool, so text from a public issue never reaches a process that can run a
command (``rules/untrusted-content-capability-lock.md``). An alert line carries
no comment text.

The committed config names no issue. A label can name a person, so the list goes
in the gitignored ``config/radar.local.json`` (``rules/operator-anonymity.md``).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .. import fetch
from ..digest import merge_recent
from ..fetch import Fetched
from ..fixtures import fixture_gh
from ..model import Result, change
from ..schedule import iso, parse_iso
from ..state import cap

NAME = "issue_watch"
DEFAULT_WINDOW_DAYS = 7
DIGEST_CAP = 60
EXCERPT_CHARS = 600
PER_PAGE = 100
MAX_PAGES = 10
FIXTURE_VIEWER = "v-example"

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass
class IssueDeps:
    """The I/O one ``collect()`` needs, injected, shaped as in ``github_repo.GitHubDeps``."""

    gh: Callable[..., Fetched]
    viewer_login: Callable[[], str | None] = lambda: None  # the gh login's own account, read once


def _watched(raw) -> dict | None:
    """One watched issue with its fields cleaned, or None when it names no
    repository or no issue number, or its label is not text."""
    if not isinstance(raw, dict):
        return None
    repo = str(raw.get("repo") or "").strip()
    number = raw.get("number")
    label = "" if raw.get("label") is None else raw["label"]
    if not _REPO_RE.match(repo) or not isinstance(number, int) or isinstance(number, bool) or number < 1:
        return None
    if not isinstance(label, str):
        return None
    return {"repo": repo, "number": number, "label": label.strip(), "key": f"{repo}#{number}"}


def settings(config: dict) -> dict:
    """This source's config with its defaults filled in; no key is required."""
    cfg = dict(config.get(NAME) or {})
    raw = cfg.get("issues")
    listed = isinstance(raw, (list, tuple))
    cfg["watched"] = tuple(issue for issue in map(_watched, raw if listed else ()) if issue)
    # how many configured entries were not kept; a value that is not a list counts as one
    cfg["dropped"] = (len(raw) if listed else int(raw is not None)) - len(cfg["watched"])
    days = cfg.get("window_days")
    cfg["window_days"] = days if type(days) is int and days > 0 else DEFAULT_WINDOW_DAYS
    cfg["operator_logins"] = tuple((config.get("github") or {}).get("operator_logins", ()))
    return cfg


def _operators(sl: dict, deps: IssueDeps, cfg: dict) -> set[str]:
    operator = {str(login).lower() for login in cfg["operator_logins"]}
    viewer = sl.get("viewer_login") or deps.viewer_login()
    if viewer:
        sl["viewer_login"] = viewer  # cached: one gh call for the life of the state file
        operator.add(str(viewer).lower())
    return operator


def _json(res: Fetched):
    try:
        return json.loads(res.body)
    except ValueError:
        return None


def _title(deps: IssueDeps, issue: dict, titles: dict) -> str:
    """The issue's title, read once and kept. An unreadable title is an empty one."""
    if issue["key"] not in titles:
        res = deps.gh(f"repos/{issue['repo']}/issues/{issue['number']}")
        data = None if res.skip else _json(res)
        if isinstance(data, dict):
            titles[issue["key"]] = str(data.get("title") or "")
    return titles.get(issue["key"], "")


def _comments(deps: IssueDeps, issue: dict, since: str | None) -> tuple[list[dict], str | None]:
    """Every comment changed since ``since``, oldest first, and a skip reason when a
    read failed. A read that is still full after ``MAX_PAGES`` pages is a failure
    too: its newest comment is unknown, so no mark may be set from it."""
    found: list[dict] = []
    base = f"repos/{issue['repo']}/issues/{issue['number']}/comments?per_page={PER_PAGE}"
    base += f"&since={since}" if since else ""
    for page in range(1, MAX_PAGES + 1):
        res = deps.gh(f"{base}&page={page}")
        rows = None if res.skip else _json(res)
        if not isinstance(rows, list):
            return found, res.skip or "unreadable answer"
        found.extend(row for row in rows if isinstance(row, dict))
        if len(rows) < PER_PAGE:
            return found, None
    return found, f"{PER_PAGE * MAX_PAGES} or more comments in one read"


def _excerpt(body) -> str:
    return " ".join(str(body or "").split())[:EXCERPT_CHARS]


def _entry(issue: dict, title: str, comment: dict, operator: set[str]) -> dict:
    login = str((comment.get("user") or {}).get("login") or "unknown")
    when = parse_iso(comment.get("created_at"))
    changed = parse_iso(comment.get("updated_at")) or when
    return {"comment_id": str(comment.get("id") or ""),
            "key": issue["key"], "repo": issue["repo"], "number": issue["number"], "title": title,
            "author": "you" if login.lower() in operator else login,
            "date": iso(when) if when else "",
            "changed": iso(changed) if changed else "",  # one form, so the newest mark is a plain maximum
            "excerpt": _excerpt(comment.get("body")),
            "label": issue["label"],
            "url": str(comment.get("html_url") or "")}


def _alert(entry: dict) -> dict:
    when = parse_iso(entry["date"])
    return change("issue_comment", NAME, repo=entry["repo"], repo_short=entry["repo"].split("/", 1)[1],
                  number=entry["number"], title=entry["title"], login=entry["author"],
                  when=when.strftime("%d %b %H:%MZ") if when else "time unknown",
                  label=entry["label"], url=entry["url"], comment_id=entry["comment_id"])


def _one_issue(issue: dict, deps: IssueDeps, sl: dict, operator: set[str]) -> tuple[list, list, str | None]:
    """This tick's digest entries and alerts for one issue, and a skip reason when its read failed."""
    seeding = issue["key"] not in sl["seeded"]
    comments, skip = _comments(deps, issue, sl["since"].get(issue["key"]))
    if skip:
        return [], [], skip
    title = _title(deps, issue, sl["titles"])
    entries = [e for e in (_entry(issue, title, c, operator) for c in comments) if e["comment_id"]]
    fresh = [e for e in entries if e["comment_id"] not in sl["seen_comment_ids"]]
    alerts = [] if seeding else [_alert(e) for e in fresh if e["author"] != "you"]
    sl["seen_comment_ids"].extend(e["comment_id"] for e in fresh)
    latest = max((e["changed"] for e in entries), default="")
    if latest:
        sl["since"][issue["key"]] = latest
    if seeding:
        sl["seeded"].append(issue["key"])
    return entries, alerts, None


def merge_digest(old: list[dict], new: list[dict], now: datetime, days: int) -> list[dict]:
    """The window's comments, newest first, as ``digest.merge_recent`` keeps them."""
    return merge_recent(old, new, key="comment_id", now=now, days=days, cap=DIGEST_CAP)


def collect(slice_: dict, deps: IssueDeps, *, now: datetime, config: dict) -> Result:
    cfg = settings(config)
    sl = dict(slice_)
    if not cfg["watched"]:
        return Result(sl, [], None, {"issues": 0, "dropped": cfg["dropped"]})
    for name, empty in (("seen_comment_ids", []), ("seeded", []), ("since", {}), ("titles", {})):
        sl[name] = type(empty)(sl.get(name) or empty)
    operator = _operators(sl, deps, cfg)
    changes, entries = [], []
    detail = {"issues": len(cfg["watched"]), "failed": 0, "dropped": cfg["dropped"]}
    for issue in cfg["watched"]:
        found, alerts, skip = _one_issue(issue, deps, sl, operator)
        entries += found
        changes += alerts
        if skip:
            detail["failed"] += 1
            detail[issue["key"]] = skip
    if detail["failed"] == len(cfg["watched"]):  # nothing was read, so this tick saw nothing new
        return Result(dict(slice_), [], skipped=f"gh: {detail['failed']} issue reads failed", detail=detail)
    sl["seen_comment_ids"] = cap(sl["seen_comment_ids"])
    sl["digest"] = merge_digest(sl.get("digest", []), entries, now, cfg["window_days"])
    detail.update(comments=len(entries), alerts=len(changes))
    return Result(sl, changes, None, detail)


def describe(result: Result) -> str:
    if result.skipped:
        return f"skipped: {result.skipped}"
    watched, dropped = result.detail.get("issues", 0), result.detail.get("dropped", 0)
    tail = f"; {dropped} entries dropped as malformed" if dropped else ""
    return f"{watched} watched issues, {len(result.slice.get('digest', []))} comments kept{tail}"


# ---------------------------------------------------------------------------
# Real and fixture I/O
# ---------------------------------------------------------------------------
def _viewer_login() -> str | None:
    res = fetch.gh("user")
    data = None if res.skip else _json(res)
    return str(data.get("login")) if isinstance(data, dict) and data.get("login") else None


def default_deps(config: dict) -> IssueDeps:
    return IssueDeps(gh=fetch.gh, viewer_login=_viewer_login)


def fixture_deps(directory: Path) -> IssueDeps:
    """Answers from ``gh.json`` in ``directory``, keyed by the ``gh api`` path without its query string."""
    return IssueDeps(gh=fixture_gh(Path(directory)), viewer_login=lambda: FIXTURE_VIEWER)
