---
name: infer
description: Read the shared metadata-only interruption verdict without inferring human presence or enabling delivery.
argument-hint: "[session-id]"
---

# /infer

Load and follow the complete protocol for `$ARGUMENTS`:

```bash
sed -n '1,240p' "${CLAUDE_DIR:-$HOME/.claude}/skills/infer/SKILL.md"
```

Bare `/infer` reads the current session. `/infer <session-id>` reads that session.
The verdict is observation-only and every alert remains a disabled dry run. In
other harnesses, `bash scripts/skill-dispatch.sh infer` returns the same protocol.
