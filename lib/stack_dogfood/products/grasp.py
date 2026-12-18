"""GRASP product adapter.

GRASP ships the ``grasp-mcp`` MCP server. Installing GRASP into a harness means
registering that server with the harness: an ``mcp add`` CLI for six CLI
harnesses, an entry in OpenCode's config file (its CLI cannot add a local
command), a plugin for Claude Code, and a JSON config entry for Cursor and the
Claude desktop app.
"""
from __future__ import annotations

import os
import re
import shutil

from ..installers import Target, cli_target, json_target, listed_json_target
from ..model import Check
from ..run import Result, run

NAME = "grasp"
_SERVER = "grasp-mcp"  # the GRASP MCP server binary

# OpenCode's schema prefers a local server under mcp.servers.<name> and marks the
# older mcp.<name> form deprecated. On 2026-12-03 OpenCode 1.19.6, the newest
# release, listed grasp as connected from each form, each in its own config folder
# (XDG_CONFIG_HOME), while an empty control listed no server. So 1.19.6 and later
# get the preferred form, and an older OpenCode the form it is known to read.
_OPENCODE_SERVERS_FROM = (1, 19, 6)


def _opencode_config() -> str:
    """The config file OpenCode reads: $XDG_CONFIG_HOME/opencode/opencode.json,
    else ~/.config/opencode/opencode.json, as bin/grip-opencode resolves it.
    A fixed ~/.config path wrote a file that OpenCode ignores whenever
    XDG_CONFIG_HOME is set (found by Codex on GRIP#10354)."""
    return f"{os.environ.get('XDG_CONFIG_HOME') or '~/.config'}/opencode/opencode.json"


def _mcp(harness, list_argv, add_argv, add_input="", disabled_token="") -> Target:
    return cli_target(
        harness,
        list_argv=list_argv,
        present_token="grasp",
        add_argv=add_argv,
        add_input=add_input,
        disabled_token=disabled_token,
    )


def _opencode_entry(abs_server: str):
    """The entry for the OpenCode installed when the install runs: the dotted
    key and value to write, or a failed Result when its version cannot be read,
    so nothing is written on a guess."""

    def entry():
        res = run(["opencode", "--version"], timeout=20)
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", res.out) if res.ok else None
        if found is None:
            why = (res.err or res.out).strip()[:80] or "no output"
            return Result(res.argv, res.code or 1, "",
                          f"could not read the OpenCode version ({why}); nothing was written")
        if tuple(int(part) for part in found.groups()) >= _OPENCODE_SERVERS_FROM:
            return "mcp.servers.grasp", {"type": "local", "command": [abs_server]}
        return "mcp.grasp", {"type": "local", "command": [abs_server], "enabled": True}

    return entry


def targets() -> list[Target]:
    abs_server = shutil.which(_SERVER) or _SERVER
    return [
        _mcp("codex", ["codex", "mcp", "list"],
             ["codex", "mcp", "add", "grasp", "--", _SERVER]),
        # gemini rejects the -- separator, and its default scope is the project
        _mcp("gemini", ["gemini", "mcp", "list"],
             ["gemini", "mcp", "add", "--scope", "user", "grasp", _SERVER]),
        # opencode 1.19's `mcp add` takes a name and a URL and no command: given
        # one, it printed its help and registered nothing (GRIP#10311). So grasp
        # goes into its config file, and its listing still decides whether grasp
        # is installed. It has listed no servers while its config named grasp,
        # which reads UNKNOWN, never MISSING (GRIP#9514).
        listed_json_target("opencode", list_argv=["opencode", "mcp", "list"],
                           present_token="grasp", config_path=_opencode_config(),
                           config_keys=("mcp.grasp", "mcp.servers.grasp"),
                           entry=_opencode_entry(abs_server)),
        # hermes connects, then asks "Enable all N tools? [Y/n/select]". When the
        # connection fails it asks "Save config anyway?" instead, and a yes saves
        # the server disabled, so a listed row that says disabled is not installed.
        _mcp("hermes", ["hermes", "mcp", "list"],
             ["hermes", "mcp", "add", "grasp", "--command", _SERVER],
             add_input="Y\n", disabled_token="disabled"),
        _mcp("amp", ["amp", "mcp", "list"],
             ["amp", "mcp", "add", "grasp", "--", _SERVER]),
        _mcp("grok", ["grok", "mcp", "list"],
             ["grok", "mcp", "add", "grasp", _SERVER]),
        _mcp("qwen", ["qwen", "mcp", "list"],
             ["qwen", "mcp", "add", "grasp", _SERVER]),
        cli_target("claude-code",
                   list_argv=["claude", "plugin", "list"],
                   present_token="grasp",
                   add_argv=["claude", "plugin", "install", "grasp@grasp"]),
        json_target("cursor",
                    config_path="~/.cursor/mcp.json",
                    dotted_key="mcpServers.grasp",
                    value={"command": _SERVER}),
        json_target("claude-desktop",
                    config_path="~/Library/Application Support/Claude/"
                                "claude_desktop_config.json",
                    dotted_key="mcpServers.grasp",
                    value={"command": abs_server}),
    ]


def checks() -> list[Check]:
    path = shutil.which(_SERVER)
    on_path = Check(f"{NAME}::server-on-path", path is not None,
                    path or f"{_SERVER} not on PATH")
    # grasp has no --version flag: its CLI requires a subcommand, so `grasp
    # --version` exits non-zero ("the following arguments are required:
    # command") and the check failed on every healthy install. `grasp --help`
    # exits 0 and carries the version line ("GRASP grasp X.Y.Z -- ..."), so
    # probe that and surface the version rather than the usage banner.
    ver = run(["grasp", "--help"], timeout=15)
    version_line = next(
        (ln.strip() for ln in ver.out.splitlines()
         if "grasp" in ln.lower() and any(ch.isdigit() for ch in ln)),
        "",
    )
    detail = (version_line or ver.out.strip() or ver.err.strip() or "no output")[:120]
    cli = Check(f"{NAME}::cli-version", ver.ok, detail)
    return [on_path, cli]
