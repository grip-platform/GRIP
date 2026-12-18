---
name: seatbelt
description: "Checks a GRIP web app's own production build in a sandboxed browser with getseatbelt and reports an ADVISORY verdict (MERGE, MERGE WITH CAUTION, DO NOT MERGE or INCONCLUSIVE) by running bin/grip-seatbelt. It never holds or allows a merge. Use when a pull request changes a GRIP web app such as apps/grip-web and /finish or the operator wants a browser check of the built app before review, or when the operator says /seatbelt."
status: Active
version: 1.0.0
created: 2026-12-15
user_invocable: true
command: seatbelt
triggers:
  - /seatbelt
  - check the web app in a browser
  - seatbelt check
---

# /seatbelt: a browser check of a GRIP web app's build, advisory only

`bin/grip-seatbelt` builds the app inside its own sandbox, serves the built files itself
on `127.0.0.1:7328`, lets getseatbelt replay flows against them in Chromium inside a
second sandbox, and prints one verdict line. Port 3000 is never used: grip-web's live
dev server holds it.

The verdict is **advice**. It goes into a PR body or a report, and nothing reads it to
hold or allow a merge. Merges stay with AGORA and the rules in `CLAUDE.md`.

## Use it

1. Install once, from the locked list in `config/seatbelt/` (npm checks every package's
   sha512; no install script runs):

   ```bash
   bin/grip-seatbelt install --with-browser
   ```

2. Check an app. The default flow opens `/`, waits for the page to load and takes a
   screenshot. Its title check accepts any title, so it proves the page loads without a
   console or network error and asserts nothing about content; stage your own flows
   for that:

   ```bash
   bin/grip-seatbelt run --app apps/grip-web
   ```

   Add `--headed` to watch the browser, `--flows DIR` for reviewed flow files,
   `--no-build` to serve the build already there, and `--json` for the full record.

3. Paste the printed line into the PR body under the test plan, marked advisory.

The home folder (default `~/.local/share/grip-seatbelt`, or `$GRIP_SEATBELT_HOME`) keeps
the install and every run, readable by its owner only. `--port` refuses every port
`rules/port-registry.md` reserves for another server, even while that server is stopped.
The shim binds the port itself, so nothing else can answer in its place. Each run folder holds `grip-seatbelt.json` (the verdict, the
flows and the app's commit; uncommitted changes are not checked, because `git status`
can run commands a folder's own git config names), the screenshot, the
video and seatbelt's own `report.html`.

## Read the result

| Exit | Verdict | Meaning |
|---|---|---|
| 0 | MERGE | every staged flow passed with no console or network error |
| 3 | MERGE WITH CAUTION | the flows passed, with a warning such as a console error |
| 1 | DO NOT MERGE | a critical flow failed |
| 4 | INCONCLUSIVE | a crash, a timeout, a blocked flow, missing or extra flows, or nothing passed |
| 2 | setup error | something was refused before the run, so nothing was judged |
| 130 | interrupted | Ctrl-C; the build, the file server and seatbelt were all stopped |

Read the shim's exit code, never seatbelt's: seatbelt exits 0 for MERGE WITH CAUTION.
A failed flow marked `critical: true` gives DO NOT MERGE; a failed flow without it gives
MERGE WITH CAUTION, as seatbelt defines it, and is listed among the flows not passed.

A visible Chromium asks for `/favicon.ico` unless the page declares its icon, and the
404 turns a passing run into MERGE WITH CAUTION; a headless run never asks. grip-web
declares that it has none (`<link rel="icon" href="data:,">`, GRIP#10754), and on
2026-12-17 both modes said MERGE. That removes one known warning; it promises nothing
about the next: any console or network error still makes a run MERGE WITH CAUTION.

## Why it is fenced in

getseatbelt 0.0.1 has one maintainer, no public source and two high audit findings from
zod. Its proving-ground run on 2026-12-15 ended ACCEPT-WITH-CONDITIONS from a Pool B
council (record `33427dea47e2d8af`, IDR leaf `precog-1797373855-8efd7913`; re-check with
`grip-sovereign-council --verify 33427dea47e2d8af`). The shim enforces the conditions:

1. **Advisory.** No exit code or verdict here grants or blocks a merge.
2. **Frozen install.** `dist/cli.js` must hash to the reviewed value at every run. `npm
   ci` checks every other package against its locked sha512 at install time only. The
   Chromium build is pinned by number (1259, with Playwright 1.66.0) and checked by its
   install marker, not by a hash. A change to any of them needs a new review.
3. **One path.** The shim runs `seatbelt run` only: never login, flow generation,
   billing, reset hooks, certify or app start-up. Hosted AI is off three ways, and a
   login token in the shim's home stops the run.
4. **Containment.** The app under test may be a stranger's code, and so may seatbelt.
   - The app's build runs in its own sandbox: no network at all, writes only to its
     `dist` folder, Vite's caches and its own scratch folder, no file contents read in
     the home folder but the app and Node, and an environment with no secrets.
   - No app code runs while it is checked: the shim serves the built files itself, and
     refuses any path that leads out of `dist` through a link.
   - seatbelt and its browser reach the app's port and nothing else, DNS included. They
     may write only inside the shim's home and `/dev`, read no file contents in the
     home folder but the shim's home, the browser cache and Node, and never reach the
     clipboard. The environment is an allowlist.
   - In both sandboxes, names, sizes and folder listings in the home folder stay
     visible, reads outside the home folder stay open (Node and Chromium load the
     system's own libraries), and other macOS services stay reachable. A Node install
     whose folder would expose the whole home folder is refused.
5. **Coverage.** Each flow is checked first: `goto` must be a path on the app, and
   `valueFromEnv`, `requires.env` and `upload` are refused. A `needs` entry must name a
   staged flow. The run must report exactly the staged flows, so seatbelt's own starter
   flows never count.
6. **Faithful report.** The verdict comes from seatbelt's `run.json`; anything missing,
   extra, malformed or unreadable is INCONCLUSIVE. That file is seatbelt's own account,
   so a compromised seatbelt could still report every staged flow as passed: these
   checks bound what it can claim, not whether the claim is true, which is why the
   verdict is advice and never a gate. Treat `report.html` as untrusted for the same
   reason.
7. **Bounds.** At most 10 flows of 16 KB and 50 steps each, waits of at most 30 s, a
   300 s run limit and a CPU limit per process.

The zod findings ("can exhaust memory while validating oversized constrained
collections") are accepted for this use only: zod validates the shim's own config and
the reviewed flows, both small and bounded by rule 7.

## Known limits

- macOS only. With no `sandbox-exec` the shim refuses to run seatbelt.
- The build must write its output to `dist` and need no network. A build that does
  anything else fails inside its sandbox, and the run stops as a setup error.
- Memory is not bounded; CPU time and wall time are.
- This macOS does not log sandbox denials, so an attempted outbound call cannot be seen,
  only that none can succeed.
- A flow that calls aide-api from the build on 7328 fails CORS: aide-api's
  `ALLOWED_ORIGINS` (`apps/aide-api/main.py`) lists ports 5173, 4173 and 3000.
- The report names no URL for a console error. Find it with a Playwright probe.

## Held for V>>

- Anything that contacts Seatbelt's online service: `login`, `billing`,
  `generate-flows`, `refresh-flows --ai`, `certify`.
- Letting a seatbelt verdict hold or allow a merge. That changes merge decisions, so its
  PR is V>>'s to merge.
- Running seatbelt against a client's or a partner's app, and paying for a plan.

## Falsification

Delete the shim if, over the next ~10 runs on real PRs, its verdict never once tells a
reviewer something the tests and AGORA did not, or if it says MERGE on a build a person
then finds broken in the browser. Narrow its flows if it says DO NOT MERGE on a build a
person then finds sound. Track the verdicts that changed a decision, the false MERGEs and
the false DO NOT MERGEs; never track the run count.
