#!/usr/bin/env python3
"""
GRIP Setup - keeps the commands in settings.json in the plain form, which runs on every platform.

Claude Code hands the command of a hook, and the one of the status line, to a shell: `sh -c` on
macOS and Linux, Git Bash on Windows (code.claude.com/docs/en/hooks and /statusline, read on
2026-12-17). That shell expands ~ and $HOME, so nothing needs a `bash -c "..."` around it.

In February 2026 Claude Code ran these commands without a shell on Windows, and until December
2026 this tool put that wrapper on there. Today the wrapper does harm. The outer shell empties a
variable that a command sets for itself, and GRIP's own settings check finds none of its
bindings (GRIP#10678). --fix takes it off again, on Windows as on the others.

Usage:
    python3 grip-setup.py --check            # Name the commands that still have the wrapper
    python3 grip-setup.py --fix              # Take it off
    python3 grip-setup.py --fix --dry-run    # Show what would change
"""

import argparse
import itertools
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from atomic_write import atomic_write  # noqa: E402

# A path that only a shell can expand: ~/ at the start or after a blank, or $HOME/.
SHELL_PATH_RE = re.compile(r"(^|(?<=\s))~/|\$HOME/")

# A whole command in bash -c "..." or bash -c '...'.
WRAPPED_RE = re.compile(r"""^bash\s+-c\s+(["'])(.*)\1$""", re.DOTALL)


def unwrap_command(command):
    """The command inside its `bash -c`, or ``command`` itself where taking that off could change it.

    In double quotes only this tool's own form counts: a backslash before every backslash and
    every quote, and nothing else escaped. An escaped $ is somebody's own work. In single quotes
    all is literal, so there it counts as long as no single quote is inside.
    """
    match = WRAPPED_RE.match(command)
    if not match:
        return command
    quote, inner = match.groups()
    if quote == "'":
        return command if "'" in inner else inner
    plain = re.sub(r'\\([\\"])', r"\1", inner)
    as_written = plain.replace("\\", "\\\\").replace('"', '\\"')
    return plain if as_written == inner else command


def plain_command(command):
    """``command`` without a wrapper that was only there to expand a path."""
    inner = unwrap_command(command)
    return inner if SHELL_PATH_RE.search(inner) else command


def find_settings_files():
    """The settings.json of the home folder, and the one of the folder where the tool starts."""
    found = {Path.home() / ".claude" / "settings.json": None, Path.cwd() / ".claude" / "settings.json": None}
    return [path for path in found if path.exists()]


def _has_command(entry):
    return isinstance(entry, dict) and entry.get("type") == "command" and "command" in entry


def find_all_hook_commands(settings):
    """Every command in the settings: where it stands, its event, and the dict that holds it."""
    commands = []
    for event_name, groups in settings.get("hooks", {}).items():
        if isinstance(groups, list):
            entries = itertools.chain.from_iterable(
                group.get("hooks", []) for group in groups if isinstance(group, dict))
            commands.extend(("hooks", event_name, entry) for entry in filter(_has_command, entries))
    if _has_command(settings.get("statusLine")):
        commands.append(("statusLine", None, settings["statusLine"]))
    return commands


def _wrapped_commands(settings):
    """One dict for each command that still has the wrapper, and the number of all commands."""
    commands = find_all_hook_commands(settings)
    issues = [{"context": f"{location}.{event_name}" if event_name else location,
               "command": entry["command"], "fix": plain_command(entry["command"]), "entry": entry}
              for location, event_name, entry in commands]
    return [issue for issue in issues if issue["fix"] != issue["command"]], len(commands)


def check_settings(settings_path):
    """The commands that still have the wrapper, and the number of all commands."""
    return _wrapped_commands(json.loads(settings_path.read_text(encoding="utf-8")))


def fix_settings(settings_path, dry_run=False):
    """Take the wrapper off. Returns what changed, and the backup beside the file if one was made."""
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    issues, _total = _wrapped_commands(settings)
    if dry_run or not issues:
        return issues, None
    for issue in issues:
        issue["entry"]["command"] = issue["fix"]
    backup_path = settings_path.parent / f"settings.{datetime.now().strftime('%Y%m%d_%H%M%S')}.backup.json"
    shutil.copy2(settings_path, backup_path)
    atomic_write(settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    return issues, backup_path


def _print_issues(issues):
    for number, issue in enumerate(issues, 1):
        print(f"  [{number}] {issue['context']}")
        print(f"      Is:    {issue['command']}")
        print(f"      Plain: {issue['fix']}")


def run_check(settings_path):
    """Print what --check found. Returns its exit code."""
    issues, total = check_settings(settings_path)
    if not issues:
        print(f"OK: all {total} command(s) are plain.")
        return 0
    print(f"{len(issues)} command(s) of {total} have a `bash -c` around them. Claude Code starts a shell "
          "itself, and the second one can break them. --fix takes it off.")
    _print_issues(issues)
    return 1


def run_fix(settings_path, dry_run):
    """Print what --fix changed, or with ``dry_run`` what it would. Returns its exit code."""
    issues, backup_path = fix_settings(settings_path, dry_run=dry_run)
    if not issues:
        print("No changes needed: all commands are plain.")
    elif dry_run:
        print(f"Would take the `bash -c` off {len(issues)} command(s):")
    else:
        print(f"Took the `bash -c` off {len(issues)} command(s). Backup: {backup_path}")
    _print_issues(issues)
    return 0


def run_on(settings_path, work):
    """``work`` on one file, with its name above. 2 means that the file could not be read or written."""
    print(f"\n--- {settings_path} ---")
    try:
        return work(settings_path)
    except json.JSONDecodeError as exc:
        print(f"Error: malformed JSON - {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return 2


def parse_arguments():
    parser = argparse.ArgumentParser(description="Keeps the commands in settings.json in the plain form")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Name the commands that have a bash -c around them")
    group.add_argument("--fix", action="store_true", help="Take it off")
    parser.add_argument("--dry-run", action="store_true", help="With --fix: show the changes, write nothing")
    parser.add_argument("--file", type=Path, action="append", help="A settings file, instead of the usual ones")
    parser.add_argument("--platform", choices=["windows", "macos", "linux"],
                        help="Changes nothing since December 2026. `grip doctor` still passes it.")
    return parser.parse_args()


def main():
    args = parse_arguments()
    settings_files = args.file or find_settings_files()
    missing = [path for path in settings_files if not path.exists()]
    for path in missing:
        print(f"Error: {path} not found", file=sys.stderr)
    if missing:
        return 1
    if not settings_files:
        print(f"No settings.json files found.\nExpected: {Path.home() / '.claude' / 'settings.json'}")
        return 1
    work = run_check if args.check else lambda path: run_fix(path, args.dry_run)
    return max(run_on(path, work) for path in settings_files)


if __name__ == "__main__":
    sys.exit(main())
