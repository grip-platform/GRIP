---
name: work
description: Use /work to track local changes, issues and pull requests through review, merge and public release.
---

# /work

The board shows the latest evidence for each card.
No card moves by hand.
A scan assigns each card to a column.

- **No linked work seen** means the scan found no linked work on a branch or pull request.
  The first column uses this wording because few pull requests link an issue.
- **In progress** means a draft pull request is open, or a worktree has commits ahead, changed files or untracked files.
- **Done** means an open pull request is ready for review.
- **Reviewed** requires an AGORA verdict of MERGE, PASS or DEFER CHANGES on the current head with at least two seats.
- **Merged** means GitHub reports the pull request as merged.
- **Public** requires a merge and a successful HTTPS check that finds the change's marker on the page.

An orange seal means some work exists only on this Mac.
STUCK means checks failed or the pull request has a conflict.
STOPPED means the board lacks a valid recent scan or the last scan is over two scan intervals old.

## Commands

Run a scan after you add a card or link evidence.
Use the card ID printed by `add` in place of the example ID.
A public URL goes on a merged pull request, so link a manual card to its pull request first.

```bash
grip-work scan
grip-work board --open
grip-work serve --port 9111
grip-work list --state reviewed
grip-work show card:login-9d6322
grip-work add "Login"
grip-work link card:login-9d6322 --evidence-of pr:1234
grip-work link pr:1234 --public-url https://example.com/login --marker "Sign in with a passkey"
grip-work kanban
```
