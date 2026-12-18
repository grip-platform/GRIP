---
name: nightly-harness-updater
description: "Unified one-shot update of EVERY AI harness on this machine (Claude Code, Codex, Aider, OpenCode, Pi, Gemini CLI, Amp, Copilot, Qwen-Code, Bailian, Cline, KiloCode, Droid, OpenClaw, Rea-Agents, Continue.dev, Crush, CodeWhale, Hermes, agy, DeepSeek Harness, HAL, GRIP itself) — registry-driven, fail-soft, run nightly at 02:00 by the launchd agent com.grip.harness-fleet-updater. Use when a harness shows an update notice, when asked to update all harnesses, to check the last run, or to change how a harness updates."
status: Active
version: 1.0.0
triggers:
  - /update-harnesses
  - "update all harnesses"
  - "nightly harness updater"
  - "harness-fleet-updater"
  - "pi update" / "claude-code update notice"
see_also:
  - launchd-automation
  - cc-auto-harness
  - nugrip
---

# /update-harnesses — nightly all-harness updater

**Plain English**: one command updates every AI harness installed on this
machine — Claude Code, Codex, Aider, OpenCode, Pi, Gemini CLI, Hermes, agy,
DeepSeek Harness, HAL, GRIP, and the other installed harness CLIs — each
through its own canonical updater. The launchd agent
`com.grip.harness-fleet-updater` runs it every night at 02:00 (or on wake if
the Mac was asleep), so the morning starts with the freshest versions the
quiet window allowed. One harness failing never blocks the rest, and a
harness whose process is live is skipped that night, never updated under a
running session.

## Run it

```bash
bin/harness-fleet-updater --dry-run   # detect + plan only, change nothing
bin/harness-fleet-updater             # full run (what launchd runs)
bin/harness-fleet-updater --now       # full run, explicit override
bin/harness-fleet-updater --only pi   # exactly one harness
bin/harness-fleet-updater --status    # report from the last real run
launchctl start com.grip.harness-fleet-updater   # trigger the agent now
```

Unknown flags are refused (exit 2) — a typo can never turn a preview into a
live fleet update. A full run outside the quiet window (00:00–06:00) is
refused unless you say `--now`; the launchd marker lets a missed 02:00 fire
catch up on wake only until 09:00 — a lid opened at 14:00 is refused and the
next night retries. A `--dry-run` is safe any time and writes nothing but its
own run log: the `latest.md` that `--status` reads is only ever written by a
real run, and a real run with any failure exits non-zero so the scheduler
sees a bad night.

Report and logs: `logs/harness-fleet-updater/latest.md` and
`logs/harness-fleet-updater/run-*.log`. A macOS notification banner fires only
when something updated or failed (a quiet night stays quiet).

## The registry (single source of truth)

`config/harness-update-registry.json` — every entry: name, kind, package/bin/
dir, update command, and process names that block the update while running.
Adding a harness is one JSON object; no script edit. The table below is a
human-readable rendering of that JSON — the JSON is the authoritative source,
and this table may lag on package names.

| Harness | Kind | Updater | Blocked by |
|---|---|---|---|
| claude-code | brew cask `claude-code@latest` | `brew upgrade --cask` | running `claude` |
| codex | brew cask | `brew upgrade --cask codex` | running `codex` |
| aider | brew formula | `brew upgrade aider` | running `aider` |
| opencode | brew formula | `brew upgrade opencode` | running `opencode` |
| pi | native (`pi update --self` — the vendor updater for the npm-installed `@earendil-works/pi-coding-agent`) | `pi update --self` | `pi` / `pi-coding-agent` |
| gemini / amp / copilot / qwen-code / bailian-cli / cline / kilocode / droid / openclaw / rea-agents / continuedev / crush / codewhale | npm global | `npm install -g <pkg>@latest` | each CLI's process names |
| hermes | native binary `~/.local/bin/hermes` | `hermes update --yes` (pre-update backup default ON) | `hermes` / `hermes-agent` |
| agy | native binary `~/.local/bin/agy` | `agy update` | `agy` |
| deepseek-harness | git `~/deepseek-harness` (deepseek-ai/deepseek-harness) | `git pull --ff-only`; if `package.json`/lockfile changed in the pulled range, `pnpm install --frozen-lockfile` | — |
| hal | git `~/.hal` | `git pull --ff-only` | dirty tree; live gateway — proc patterns AND listeners on ports 4010/4011. Consequence: while the gateway runs (it is this machine's always-on LLM gateway), HAL **never** auto-updates by design; stop the gateway to let it update. |
| grip | run (command list) | `grip-tree-sync --shared` then `grip-pi-bridge` (pi prompts follow GRIP commands) | grip-tree-sync's own dirty-tree decline |

## Safety gates (hard — never relax these)

- **Never update a running harness.** `pgrep` guard per entry, with the
  updater's own process tree excluded from every match (a `--only <name>` run
  can never self-detect as "running"); a live process means SKIP that night,
  retry the next. Port guards are fail-CLOSED: if `lsof` is missing, a
  port-guarded harness (HAL) is treated as live and skipped — an unprovable
  guard skips, it never proceeds. Fail-safe bias: a false skip costs one
  night; a false update breaks a live session.
- **Never pull over work.** Git entries use `--ff-only` and skip a dirty tree;
  HAL additionally skips while the gateway daemon is live (its code must not
  change under the running server).
- **Fail-soft.** Every entry is isolated; the summary line is honest
  (updated/noop/skipped/not-installed/failed) and a banner fires on any
  change or failure. A not-installed brew/npm entry also logs what the
  package manager says about the name, so a wrong registry package name is
  loud, never silent.
- **Quiet window.** 02:00 calendar fire; if the Mac is asleep, launchd runs the
  missed job at wake, and the agent's env marker lets that catch-up proceed
  only until 09:00 — beyond that the gate refuses even with the marker (a
  missed fire must never run the fleet at 14:00). `--now` is the explicit
  operator override; a bare daytime full run is refused.
- **Locked.** mkdir lock with a per-harness pid-file heartbeat; stale after
  8h (above the 6.4h worst-case run), stolen only from a truly dead run, and
  a run releases only a lock it still owns — two runs can never interleave.
- **Known blind spot**: pi's host process is not visible to pgrep in headless
  harness mode, so a live headless pi session would not block `pi update`. The
  02:00 window is the protection; do not `--only pi` while a pi session runs.

## Troubleshooting

- `--status` says FAIL for a harness → read `run-*.log`; each failure carries
  the before-version. brew failures: run `brew update` once by hand. npm: the
  package may have moved scope. git: diverged tree — resolve by hand, never
  force.
- Agent not firing → `launchctl list | grep harness-fleet`; re-bootstrap from
  `config/launchd/com.grip.harness-fleet-updater.plist.template` (sed-install,
  then `launchctl bootstrap gui/$(id -u)`).
- A harness the machine does not have → SKIP-NOT-INSTALLED is normal, not an
  error; the registry is one fleet-wide file.

## Falsification

This skill is wrong if, over 30 days: a session still opens with an
update-available notice for a registered harness (the job missed it — check
the agent and the pgrep guards), OR a running session was ever broken by an
update (a running-guard failed — fix it, never relax it), OR the nightly log
shows repeated FAIL entries that nobody read (the report is theatre — wire the
banner/report into the operator's morning).

## Origin

Born 2026-12-04 from two live notices — pi (1.4.0 → 1.8.0, `pi update`) and
claude-code (`brew upgrade claude-code@latest`) — read by HAL vision
(gemini-3.8-flash via the :4010 gateway) instead of macOS OCR, per V>>.
