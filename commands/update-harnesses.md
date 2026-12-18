---
name: update-harnesses
description: "Update every AI harness on this machine to its latest version (Claude Code, Codex, Aider, OpenCode, Pi, Gemini, Amp, Hermes, agy, DeepSeek Harness, HAL, GRIP, and more) via the nightly harness-fleet-updater. Run nightly at 02:00 by launchd; run manually with --dry-run / --now / --only <name>."
argument-hint: "[--dry-run | --now | --only <harness> | --status]"
harness: universal
---

# /update-harnesses

Load the nightly-harness-updater skill and run its program:

```
Skill(skill="nightly-harness-updater")
```

Direct CLI:

```bash
bin/harness-fleet-updater --dry-run   # plan only, change nothing
bin/harness-fleet-updater             # full run (what launchd runs at 02:00)
bin/harness-fleet-updater --only pi   # one harness only
bin/harness-fleet-updater --status    # last run's report
```

One command updates every harness through its own canonical updater, fail-soft,
never under a running session. Registry: `config/harness-update-registry.json`.
