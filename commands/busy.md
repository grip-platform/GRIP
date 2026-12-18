---
name: busy
description: Hold non-urgent interruptions through the existing TTL-bounded session-mode marker, independently of /afk.
argument-hint: "[on [--ttl seconds] [--note text] | status | off]"
---

# /busy

Load and follow the complete protocol for `$ARGUMENTS`:

```bash
sed -n '1,220p' "${CLAUDE_DIR:-$HOME/.claude}/skills/busy/SKILL.md"
```

Bare `/busy` activates the default one-hour hold. Use `/busy status` to inspect it
and `/busy off` to remove only this hold. In other harnesses,
`bash scripts/skill-dispatch.sh busy` returns the same protocol body.
