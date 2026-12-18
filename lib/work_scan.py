"""Collect and persist one work tracker snapshot."""

import json
import os
import tempfile
from collections import Counter
from dataclasses import fields, replace
from pathlib import Path

from lib import work_board, work_collect_git, work_collect_github, work_probe, work_tracker

INTERVAL_S = 300
_KINDS = {"branch": "branch", "worktree": "branch", "pr": "pr", "issue": "issue", "card": "manual"}
_FIELDS = {field.name for field in fields(work_tracker.Evidence)}


def _read_rows(state_dir, name):
    # _records yields None for each unusable line (so load_latest can count them); skip them.
    return [row for row in work_tracker._records(state_dir / name) if row is not None]


def _atomic_write(path, content):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            if hasattr(os, "fchmod"):  # absent on Windows before Python 3.13
                os.fchmod(fd, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _make_cards(rows, links, probe, now):
    evidence = {}
    metadata = {}
    for key, title, data in rows:
        metadata[key] = (title, _KINDS[key.partition(":")[0]])
        evidence[key] = work_tracker.Evidence(**{k: v for k, v in data.items() if k in _FIELDS})

    for link in links:
        key, url = link.get("id"), link.get("public_url")
        if not isinstance(key, str) or not key.startswith("pr:") or key not in evidence:
            continue
        if not isinstance(url, str) or not url:
            continue
        item = evidence[key]
        if item.pr_state != "merged":
            continue
        sha = item.merge_sha
        markers = [sha, sha[:7]] if sha else []
        declared = link.get("markers")
        if isinstance(declared, list):
            markers.extend(declared)
        ok, reason = probe(url, markers)
        evidence[key] = replace(item, public_url=url, probe_ok=ok, probe_reason=reason)

    return [work_tracker.make_card(key, *metadata[key], item, now)
            for key, item in evidence.items()]


def _link_cards(cards, links):
    visible = {card.id: card for card in work_tracker.link(cards)}
    targets = {}
    for link in links:
        source, target = link.get("id"), link.get("evidence_of")
        if isinstance(source, str) and isinstance(target, str) and source != target:
            targets[source] = target  # the latest link for a card wins
    for source, target in targets.items():
        if source.startswith("card:") and source in visible and target in visible:
            card = visible[target]
            visible[target] = replace(card, reason=f"{card.reason} for {source}")
            del visible[source]
    return list(visible.values())


def _board_card(card, url):
    row = dict(id=card.id, title=card.title, kind=card.kind, state=card.state,
               reason=card.reason, flags=sorted(card.flags), updated_at=card.updated_at)
    if url:
        row["url"] = url
    if card.state == "reviewed":
        e = card.evidence
        row["receipt"] = f"AGORA {e.agora_verdict} · {e.agora_seats} seats · head {e.head_sha[:7]}"
    return row


def scan(state_dir, repo_root, repo, now, git_collect=None, gh_collect=None, probe=None,
         mode="static") -> dict:
    """Run one scan and count only cards visible after linking."""
    if git_collect is None:
        git_collect = work_collect_git.collect
    if gh_collect is None:
        gh_collect = work_collect_github.collect
    if probe is None:
        probe = work_probe.probe

    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = work_tracker._utc(now)
    git_rows, git_problems = git_collect(repo_root)
    gh_rows, gh_problems = gh_collect(repo, now=now)
    rows = list(git_rows)
    urls = {}
    for key, title, data, url in gh_rows:
        rows.append((key, title, data))
        urls[key] = url
    for row in _read_rows(state_dir, "manual.jsonl"):
        key = row.get("id")
        if isinstance(key, str) and key.startswith("card:"):
            rows.append((key, row.get("title", ""), {}))

    links = _read_rows(state_dir, "links.jsonl")
    cards = _link_cards(_make_cards(rows, links, probe, now), links)
    previous = work_tracker.load_latest(state_dir)
    for index, card in enumerate(cards):
        old = previous.get(card.id)
        if old and old.state == card.state:
            cards[index] = replace(card, updated_at=old.updated_at)

    work_tracker.append_scan(state_dir, now, cards)  # stores the cards and the scan record
    stamp = now.isoformat()
    board = {
        "scanned_at": stamp, "now": stamp, "interval_s": INTERVAL_S, "mode": mode,
        "cards": [_board_card(card, urls.get(card.id)) for card in cards],
    }
    # board.json is the live server's change signal, so the page it announces goes first.
    _atomic_write(state_dir / "board.html", work_board.render_html(board))
    _atomic_write(state_dir / "board.json", json.dumps(board))
    return {
        "counts": dict(Counter(card.state for card in cards)),
        "mac_only": sum("mac_only" in card.flags for card in cards),
        "stuck": sum("stuck" in card.flags for card in cards),
        "total": len(cards),
        "problems": [*git_problems, *gh_problems],
    }
