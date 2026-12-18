---
name: just-quickly
description: Execute one bounded read-and-write side request without losing the primary task, or preserve a durable reminder through existing steering.
argument-hint: "<one bounded side request, or remind <complete note>>"
---

# /just-quickly

Load and follow the complete protocol for `$ARGUMENTS`:

```bash
sed -n '1,220p' "${CLAUDE_DIR:-$HOME/.claude}/skills/just-quickly/SKILL.md"
```

Use `/just-quickly` rather than replacing or wrapping Claude Code's native
`/btw`. In other harnesses, `bash scripts/skill-dispatch.sh just-quickly`
returns the same protocol body.
