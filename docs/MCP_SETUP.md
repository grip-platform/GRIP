# MCP Server Setup Guide

Extend Claude Code capabilities via Model Context Protocol (MCP) servers.

## Adding a Server

A server that needs no secret:

```bash
claude mcp add --scope user <name> -- npx -y <package>
```

A server that needs a token or another secret. Run this in your own terminal, outside Claude Code:

```bash
~/.claude/bin/grip-mcp-add example --secret EXAMPLE_TOKEN -- npx -y @example/server
```

It asks for the secret and shows nothing as you type. Claude Code then reads the secret on standard input, so it is not in the command, the shell history or a chat. Never pass a secret with `-e`: other programs on the machine can read a command's arguments while it runs.

`--scope user` keeps a server for all your projects, in `~/.claude.json`. `--scope project` writes `.mcp.json`, which everyone who has the repository can read, so put no secret there.

`/install-mcp` walks through the same steps.

## Installed Servers

### playwright

Browser automation and E2E testing.

- **Provider**: @executeautomation/playwright-mcp-server
- **Status**: Installed
- **Use Case**: Browser automation, screenshot capture, E2E testing
- **Integration**: Used by e2e-test-generation skill

### context7

Real-time framework documentation.

- **Provider**: @context7/mcp-server
- **Status**: Installed
- **Token Savings**: ~3,000 (reduces web searches)
- **Capabilities**: React, Next.js, Vue, TypeScript, etc.

### github

PR and issue management.

- **Provider**: @modelcontextprotocol/server-github
- **Status**: Installed
- **Token Savings**: ~2,000 per PR workflow
- **Requires**: GITHUB_TOKEN environment variable

### notion

Documentation sync.

- **Provider**: @notionhq/client
- **Requires**: NOTION_TOKEN environment variable
- **Use Case**: Sync docs between Claude Code and Notion

### filesystem

Enhanced file operations.

- **Provider**: @modelcontextprotocol/server-filesystem
- **Note**: May be redundant with built-in tools

## Available Servers (Not Installed)

### sequential-thinking

Structured reasoning for complex problems.

- **Type**: GitHub repository (requires manual clone)
- **Token Savings**: ~5,000 for complex problems
- **Use Case**: Multi-step reasoning, planning, debugging
- **Installation**: Clone from GitHub manually

## Configuration Files

### Active Configuration

`~/.claude.json` (user scope) or `.mcp.json` (project scope)

```json
{
  "mcpServers": {
    "server-name": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@package/name"],
      "env": { "TOKEN": "value" }
    }
  }
}
```

## Agent Integration

### PR Workflow Agent + GitHub MCP

- Create PRs directly via MCP
- Read PR comments for review responses
- Token savings: ~2k per PR cycle

### Context Refresh Agent + Context7 MCP

- Fetch latest framework docs
- Reduces WebFetch tool usage
- Token savings: ~1k per framework query

## Verification

Check installed servers:

```bash
claude mcp list
```

## Troubleshooting

### Server not connecting

1. Check `claude mcp list` for status
2. Verify environment variables are set
3. Check server logs in Claude Code output

### Environment variables

For servers requiring tokens:

```bash
export GITHUB_TOKEN=your_token
export NOTION_TOKEN=your_token
```

Add to `~/.zshrc` or `~/.bashrc` for persistence.

### Wrong configuration location

Claude Code merges MCP servers from three layers (later overrides earlier):

| Layer | File | Scope | Write method |
|-------|------|-------|--------------|
| User | `~/.claude.json` top-level `mcpServers` | All projects | `claude mcp add --scope user` |
| Local | `~/.claude.json` `projects[path].mcpServers` | One project | `claude mcp add` (default) |
| Project | `<cwd>/.mcp.json` | Team-shared | `claude mcp add --scope project` |

Precedence: Local > Project > User.

`~/.claude/.mcp.json` is the **project-scoped** config for the GRIP repo.
It loads when cwd is `~/.claude/`. It is NOT ignored — it is where GRIP's
universal servers (grip-channel, code-index, grip-apps) are defined for
GRIP development sessions.

**WARNING**: A `.mcp.json` at `~/` (HOME root) makes Claude Code treat
the entire home directory as a project root, causing filesystem traversal.
Use `claude mcp add --scope user` instead for machine-wide servers.

Use `claude mcp add` to ensure correct location.
