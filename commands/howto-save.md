---
description: How to keep your work across sessions with /save and /recall.
disable-model-invocation: false
---

# /howto-save -- keep your work

**HOOK.** A `/clear` empties the window. GRIP's memory keeps what mattered.

**WORKED EXAMPLE.** Inside a session:

```
/save
/recall --quiet
```

`/save` writes the session's insights, state and context to GRIP's memory. `/recall --quiet` prints one line, such as `recall: 8/9 ok, Gen 2910 (0.2s)`. It counts the memory parts GRIP could read, out of all of them. `Gen` is the number of the latest saved session, and the last figure is how long the read took.

**### Your Turn.** Run `/save`. Then run `/recall --quiet`. **Completion gate:** a line starts with `recall:` and shows a count, such as `8/9 ok`.

**COMPREHENSION CHECK:**

```
Reply A, B, or C:
  A) /save makes a backup of my files
  B) /save writes GRIP's memory, so the next session knows what happened
  C) Not sure, show me again
```

(B is the move.)

**NEXT.** Your work survives a `/clear`. Next: your allowance, `/howto-budget`.

For a child: Type `/save`. GRIP remembers.
