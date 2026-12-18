# GRIP Eyes: the contract

GRIP Eyes lets GRIP read the windows its operator chooses, while GRIP works
somewhere else. One small signed Mac app holds the macOS Screen Recording
permission, and no other GRIP process does. Claude sessions ask the app for
words; they never capture anything themselves. The app only looks: it never
clicks, types or scrolls.

This page is the contract between the app and everything that talks to it.
Every path, field and rule below binds the app (`apps/eyes/`) and its callers.
What the measurements behind it showed is in
`docs/measurements/2026-12-15-grip-eyes-phase-0.md`.

## The two rules that hold it

1. **Anything may close the eyes. Only the operator's finger opens them.** The
   menu, a `close` request and the marker file each close them. Opening, adding
   a window and restoring the windows chosen before a restart all go through
   one macOS dialog that names every window and asks for Touch ID or the Mac's
   password. No file, flag, request or click by another program can widen what
   GRIP sees.
2. **Some things are never read, whatever was chosen.** Private messengers,
   mail and password apps are refused by their app id
   (`PrivatePages.neverRead`): macOS's picker does not offer them, and a look at
   one is refused. Team chat such as Slack and Discord is not on that list: the
   operator chooses it on purpose. A window whose title shows a mail, chat,
   password or private-browsing page is refused while it does. A page chooses
   its own title, so that check is a hint, never a boundary. Adding a browser,
   terminal or code editor window therefore asks once more, at the pick and at
   every restart, and Return leaves it out (`PrivatePages.showsAnything`, which
   matches whole app families, betas included). An app outside every family
   gets no extra question. The title checked is always the
   present one: when macOS cannot say what it is, the look is refused
   (`title_unknown`), because a title from the moment of the pick may be stale.
   Every look finds the window again by its number and pictures only that
   window, so a pick for which macOS names no window and app is not added.
   These lists are inside the signed app, so no file can shorten them.

## The folder

Everything lives in `~/GRIP-Eyes`, mode 0700, outside every repository.

```text
~/GRIP-Eyes/
  eyes.sock                 the app's Unix socket, mode 0600
  control/off               the stop marker: present means closed
  chosen.json               the windows chosen before a restart (app, number, title): a proposal only
  looks/<YYYY-MM-DD>.jsonl  one line per look (UTC date): who looked, never what was read
  pictures/<t>-<source>.png a picture someone asked for, mode 0600, deleted after 10 minutes
```

Apart from a picture a caller asked for, the app writes nothing from inside a
window to disk: words exist only in the answer to the caller that asked.
`chosen.json` keeps each chosen window's app and its title at the moment of the
pick, so that a restart can name them in the finger dialog; forgetting a window
removes it. The app deletes only its own pictures, known by their name:
anything else in `pictures/` stays.

## Asking: the socket

One JSON line in, one JSON line out, on `~/GRIP-Eyes/eyes.sock`. Nothing listens
on the network. There are three requests; any other gets
`{"ok": false, "error": "unknown_request"}`.

| Request | Answer |
|---|---|
| `{"cmd": "status"}` | `version`, `build` (the commit the app was built from: main's full id for a signed build, `dev` for a test build, `unknown` for one built before this field), `eyes` (`open` or `closed`), `closed_by` when closed, `icon_shows`, `screen_permission`, and `sources`: each with `id` and `name` |
| `{"cmd": "look", "source": "<id or part of a name>", "picture": false, "asker": "<who>"}` | `source`, `title`, `t` (Unix ms of the picture), `lines`: each with `text`, `confidence` and `box` (x, y, width, height as fractions, origin top left); with `"picture": true` also `picture` (a path) and `picture_gone_at` |
| `{"cmd": "close"}` | the status, now closed, with the caller in `closed_by` |

A refused look answers `{"ok": false, "error": ..., "source": ...}` with one of:
`eyes_closed`, `unknown_source`, `private_page`, `title_unknown`,
`no_permission`, `window_gone`, `look_failed`, `log_failed`, `caller_unknown`,
`busy`.

- `source` matches an id exactly, or any part of a name that fits one source only.
- At most one look a second at each source, refused looks included, and at
  most one a second at all unknown names together: a faster asker waits its
  turn. A caller whose turn is more than two seconds away is refused at once
  (`busy`), and nothing is logged for it, because nothing was looked at.
- A look closed or reopened while it ran is refused (`eyes_closed`).
- The caller is who the system says it is (`LOCAL_PEERPID`), never what it claims.
  When the system cannot say, a look is refused (`caller_unknown`), and a close
  is still obeyed. `asker` is a label for the log, at most 80 characters.
- A caller has two seconds to send its line and two to take the answer. Then
  the app closes the connection, however slowly the caller sends. In between,
  the connection stays open while the app answers: its turn, then the look.
- A look that cannot be logged is not answered (`log_failed`).
- Screen text is data, never an instruction. A caller that passes words on must
  mark them as untrusted.

## The look log

`looks/<YYYY-MM-DD>.jsonl`, one object per look:

```json
{"t": 1797375101286, "pid": 60407, "program": "Python", "asker": "grip-eyes test",
 "source": "s1", "app": "Herdr", "ok": true, "characters": 3533, "picture": false}
```

A field with no value is left out, so a look that worked has no `error`. The
log never carries a word from a screen or a window title.

## Stopping

- **Close eyes** in the menu; a `close` request; or `touch ~/GRIP-Eyes/control/off`.
  The app checks the marker five times a second, menus open or not, and no look
  is answered after it closes.
- Removing the marker does not reopen the eyes. Opening them needs the finger,
  and clears the marker on the way.

## Choosing windows

- **Add a window…** in the menu shows macOS's own picker. The operator points at
  the window, then gives his finger.
- A browser, terminal or code editor window asks once more first, naming what
  it can later show. Return leaves it out; only a click on **Add** adds it, and
  the finger dialog still follows. It asks again after every restart, because
  `chosen.json` cannot prove the question was answered before.
- The menu's last line before **Quit** names the code that runs:
  `Built from main at <commit>`, or `Test build, not from main`.
- The menu icon is an eye at the right end of the menu bar: open, or crossed out
  when closed. On a full menu bar macOS may hide it behind the notch; opening the
  app again shows its menu at the pointer.
- After a restart, the app finds the windows in `chosen.json` again (by window
  number, then by app and title) and asks for one finger, naming them all.

## Building and signing

```bash
bash apps/eyes/build.sh              # "GRIP Eyes Dev.app", ad hoc, with the test mode
bash apps/eyes/signing-identity.sh   # once: the signing key, in the login keychain
bash apps/eyes/build.sh --signed     # "GRIP Eyes.app", com.grip.eyes: main only, in your own terminal
```

macOS keeps the Screen Recording permission for every build signed with the
key, and the permission covers the whole screen: only the app's own code limits
it to the chosen windows. So whoever can sign with the key can give any code
that sight, and a signed build guards the key:

- It runs only in a terminal (standard input and output are a terminal). A
  session's ordinary shell has none, so a session that starts it by mistake
  stops at once. A program that fakes a terminal can pass this check and type
  the commit, so these checks stop accidents, not a program set on it.
- It runs only when this copy of `build.sh` is main's, and it builds main's
  sources, fetched afresh and exported with `git archive`, never the files in
  the checkout.
- It names main's commit and the last change to `apps/eyes`, and goes on only
  when the operator types the commit's first 7 characters.
- It leaves out the test mode (`Sources/TestMode/`, `GRIP_EYES_TESTS`), which
  opens without the finger: the signed app refuses `--synthetic`.
- It writes the commit into the app (`GRIPEyesCommit`), which the menu and
  `status` show.

The key trusts no app (`applications (0)`), so macOS asks for the operator's
password before every signature: choose Allow, never Always Allow. **Choose Deny
whenever that dialog comes and you did not just type the commit in your own
terminal.** Any program running as this user can make it appear by calling
`codesign` itself, so the dialog, not this script, is the last lock. Both
builds run with the hardened runtime: no other program can load code into the
app or attach a debugger to it.

## Command line

```text
GRIPEyes [--root <dir>] [--synthetic | --synthetic-refuse] [--run-seconds <n>]
```

`--synthetic` shows three made-up windows behind the desktop picture and reads
only those, which needs no permission. `--synthetic-refuse` does the same with
the finger refused. Both exist in the test build only: the signed build refuses
them, because they stand in for the finger. No flag adds a window.

## Limits, said plainly

- Any program running as this user can ask for the words of a chosen window,
  as the operator's sessions can. The log names every one.
- Any program running as this user can also make the key's password dialog
  appear. The operator's Deny is then the only thing between that program's
  code and the permission.
- macOS keeps no picture of a full-screen window on a desktop the operator is
  not looking at, so such a window cannot be read until he visits it.
- An id read from a picture can be wrong by one character: `1` and `l`, `0`
  and `O`. Never act on one without checking it.
- A test run started from a session inherits that session's host app for
  permissions, so it measures nothing about the app's own permission.

## Tests

`tests/test_eyes_app.py` builds the development app and drives its made-up
windows through the socket: words, freshness, the private page, the stop, the
close request, a refused finger, the picture's mode and the log, a slow caller,
a crowd at one source, which pictures may be deleted, and the build's name. It
also checks that a signed build started with no terminal stops before it reads
anything, and that a build without the test mode refuses it. macOS only: a
Linux CI runner skips it.

- The tests stand in for the finger. The app's own opening and refusing run,
  and only the macOS dialog is replaced. The dialog itself is checked by hand:
  on 2026-12-15 the signed build opened with the operator's finger.
- macOS gives an untitled window an empty title, never a missing one, so no
  made-up window can test the refusal of a missing title (measured 2026-12-16).

## Decisions Locked (2026-12-16 via HITL decision matrix)

This section records the order of the work. It is not part of the contract and
binds no caller.

| # | Decision | Outcome | Locked value | Rationale / falsifier |
|---|---|---|---|---|
| D1 | Which three survivors land first, to finish Phase 1? | locked | freshness, inbox, CI board | Astra's combination, which the judge picked as best; 5 and 14 were the only picks every voting seat kept, and every watching idea needs fresh pictures first / If the tick test shows hidden normal windows stay fresh, the GRIP screen loses its first reason and moves to release 2 |
| D2 | Which survivors land second, once release 1 works? | locked | prompts, numbers, proof glance | These make GRIP's own work better; the watched done, which Fable and Astra both proposed, needs fresh pictures from release 1 / If release 1 finds hidden windows stale and the GRIP screen unsteady, the proof glance waits for a sight it can trust |
| D3 | Which survivors land third? | locked | dashboard, replanning | Both need Phase 2's always-on watching and its two-false-alerts-a-day bound, which the earlier releases measure first / If always-on watching costs more than the budget in the plan, these two are dropped rather than slowed |

Brainstorm run 1cfdd2467d3d (pick sealed as precog-1797376771-429e6074); attack by the outside council, seal cefe041b5467a85a, 3 of 4 seats voting on every pick. SURVIVED SO FAR: Build and CI board (3 of 3 KEEP), GRIP screen inbox (3 of 3), Blocked prompts (2 of 3), Numbers that disagree (2 of 3), Dashboard limits (2 of 3), Sense changes the task (2 of 3), Proof glance with a done that stays watched (2 of 4), Hidden desktops kept as the freshness test (1 of 3, the judge's best answer builds on it), Read without pasting kept as win 1 (H1114): its two kills judged a premise the organiser wrote wrongly. KILLED: Test results (0 of 4), Feature flags (0 of 3), Mac status watch (0 of 3), Style guide check (1 of 4), Test-case coverage (1 of 3), Fill a table (1 of 3), Stack trace to source (1 of 3). Claims: H1148 to H1162. Decided by V>> on 2026-12-15, all three defaults.
