"""Collect read-only GitHub evidence for work cards."""

import json
import subprocess
from datetime import datetime, timedelta, timezone

from lib.agora_verdict_router import latest_agora_verdict, verdict_matches_head

_RED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"}
_SEATED = {"MERGE", "PASS", "DEFER_CHANGES"}


def _gh(args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


def _comments(output):
    """Decode adjacent arrays emitted by gh api --paginate."""
    decoder = json.JSONDecoder()
    comments = []
    output = output.strip()
    if not output:
        raise ValueError("empty comments response")
    pos = 0
    while pos < len(output):
        page, pos = decoder.raw_decode(output, pos)
        if not isinstance(page, list):
            raise ValueError("expected a comments array")
        comments.extend(page)
        while pos < len(output) and output[pos].isspace():
            pos += 1
    return comments


def _pr_fields(pr, state):
    merged = state == "merged"
    issues = pr.get("closingIssuesReferences") or []
    return {
        "pr_number": pr["number"],
        "pr_state": state,
        "pr_draft": False if merged else pr["isDraft"],
        "head_sha": None if merged else pr.get("headRefOid"),
        "merge_sha": (pr.get("mergeCommit") or {}).get("oid") if merged else None,
        "issue_number": issues[0]["number"] if issues else None,
        "checks_red": not merged and any(
            (check.get(key) or "").upper() in _RED
            for check in pr.get("statusCheckRollup") or []
            for key in ("conclusion", "state")
        ),
        "conflicted": not merged and pr.get("mergeable") == "CONFLICTING",
    }


def collect(repo, gh=None, merged_days=14, now=None):
    """Return (cards, problems). List failures propagate to the caller."""
    if gh is None:
        gh = _gh
    if now is None:
        now = datetime.now(timezone.utc)
    since = (now - timedelta(days=merged_days)).date().isoformat()
    cards = []
    problems = []

    def listing(name, kind, state, limit, columns, *filters):
        rows = json.loads(gh([
            kind, "list", "-R", repo, "--state", state, *filters,
            "--limit", str(limit), "--json", columns,
        ]))
        if len(rows) == limit:
            problems.append(f"truncated: {name} returned the limit of {limit}")
        return rows

    opened = listing(
        "open PRs", "pr", "open", 1000,
        "number,title,isDraft,headRefOid,url,updatedAt,closingIssuesReferences,mergeable,statusCheckRollup",
    )
    merged = listing(
        "merged PRs", "pr", "merged", 1000,
        "number,title,url,mergeCommit,closingIssuesReferences", "--search", f"merged:>={since}",
    )
    issues = listing("open issues", "issue", "open", 5000, "number,title,url")

    for state, prs in (("open", opened), ("merged", merged)):
        for pr in prs:
            n = pr["number"]
            fields = _pr_fields(pr, state)
            cards.append((f"pr:{n}", pr["title"], fields, pr["url"]))
            if state == "merged" or fields["pr_draft"]:
                continue
            try:
                raw = gh(["api", f"repos/{repo}/issues/{n}/comments", "--paginate"])
                latest = latest_agora_verdict(_comments(raw))
            except Exception as error:
                problems.append(f"pr:{n}: comments fetch failed: {error}")
                continue
            if latest and verdict_matches_head(latest, fields["head_sha"]):
                fields.update(
                    agora_verdict=latest["verdict"],
                    agora_head_sha=fields["head_sha"],
                    agora_comment_id=latest["comment_id"],
                    agora_seats=2 if latest["verdict"] in _SEATED else 0,
                )

    for issue in issues:
        n = issue["number"]
        fields = {"issue_number": n, "issue_state": "open"}
        cards.append((f"issue:{n}", issue["title"], fields, issue["url"]))
    return cards, problems
