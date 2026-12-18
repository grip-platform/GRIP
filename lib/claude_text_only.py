"""The flags that make a ``claude -p`` call text-only: no built-in tool, no MCP server, and
none of the operator's instructions.

A council or roundtable seat that runs Claude Code as a subprocess is asked for an
answer, never for an action. ``--allowedTools ""`` does not deliver that: it only
pre-approves tools. The model still sees every tool, and the operator's
settings.json approves many Bash commands on its own, so such a seat can run them.

Measured 2026-11-11 on Claude Code 2.1.319 with claude-haiku-5-5, asked to run
``echo GRIP_PROBE_7`` through Bash: with ``--allowedTools ""`` alone the call took
two turns and answered ``GRIP_PROBE_7``, so the command ran; with these flags it
took one turn, ran nothing, and its prompt shrank from about 138K to 99.6K tokens
because no tool definitions were sent. The same day the /ultrathink trio's Fable
seat, launched with ``--allowedTools ""``, ran Bash and ripgrep in a GRIP worktree
until its 300-second timeout ended the call.

``--tools ""`` removes every built-in tool (``claude --help``: 'Use "" to disable
all tools'), and ``--strict-mcp-config`` with no ``--mcp-config`` loads no MCP
server. That is a capability lock, not a prompt setting
(rules/untrusted-content-capability-lock.md): an unknown tool name could only
leave fewer tools, never more. ``lib/headless_run.py`` and
``lib/lexicon/tokencount.py`` reached the same conclusion for their own calls.

``--safe-mode`` keeps the operator's instructions out of the seat's prompt. Per
``claude --help`` it starts "with all customizations (CLAUDE.md, skills, installed
plugins, hooks, MCP servers, custom commands and agents, output styles, workflows ...)
disabled", while "Auth, model selection, built-in tools and plugins, and permissions
work normally". Measured 2026-12-11 on Claude Code 2.1.345 with claude-haiku-5-5,
asked for one word in a GRIP checkout: without it a seat carried 128,559 tokens of
context and wrote 845 tokens; with it, 3,659 tokens. The council's Fable seat had read
128,664 such tokens through HAL's wire to answer "OK". ``--bare`` is no substitute:
its auth "is strictly ANTHROPIC_API_KEY or apiKeyHelper (OAuth and keychain are never
read)", which would move a seat off the subscription onto the paid key.
"""

TEXT_ONLY_FLAGS = ("--tools", "", "--strict-mcp-config", "--safe-mode")

#: The level a seat thinks at. A seat only gives a verdict, and such an agent never runs above
#: high (rules/fan-out-spends-the-weekly-limit.md). Without the flag it would fall to the model's
#: own default, which is medium for Fable 5.2 and Opus 5.5.
SEAT_EFFORT_FLAGS = ("--effort", "high")
