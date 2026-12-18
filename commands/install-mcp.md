# Install MCP Server Command

Add an MCP server to Claude Code for all your projects, without a token in the chat or on a command line.

## Usage

```text
/install-mcp [what you want to connect]
```

## Steps

1. Run `claude mcp list`. If the server is there already, say so and stop.
2. Find the server's package and its settings on the vendor's own page, and name that page. Check that the package exists with `npm view <package> version deprecated`. Never install a name that you guessed.
3. Choose the form:

   - **No secret needed.** Run it yourself:

     ```bash
     claude mcp add --scope user <name> -- npx -y <package>
     ```

   - **A token or another secret needed.** Never ask for the secret in the chat, because the session's history keeps it. Give the user one command, with the real name, secret and package filled in, to run in their own terminal:

     ```bash
     ~/.claude/bin/grip-mcp-add example --secret EXAMPLE_TOKEN -- npx -y @example/server
     ```

     It asks for the secret and shows nothing as they type. A setting that is no secret goes in with `--env NAME=VALUE`. Inside a session the command refuses to run.

4. Ask the user to restart Claude Code, then run `claude mcp list` and report what it says about the server.

## Where the server is kept

| Scope | File | Use |
|-------|------|-----|
| `user` | `~/.claude.json` | All your projects, on this machine only |
| `project` | `.mcp.json` in the repository | Everyone who has the repository. Put no secret there |
| `local` | `~/.claude.json`, under one project | One project, on this machine only |

## Troubleshooting

- **The server does not appear.** Restart Claude Code completely, then run `claude mcp list`.
- **The token does not work.** Run `claude mcp remove <name>`, then add the server again with the command from step 3.
- **"Claude Code did not add the server."** The line above it gives the reason. `grip-mcp-add` needs Claude Code 2.1.327 or newer.

## See Also

- `claude mcp --help`
- `docs/MCP_SETUP.md`
- `/connect-slack`
