#!/usr/bin/env python3
"""Run only ``rea mcp`` inside GRIP's macOS research sandbox.

``mcp-servers/rea/start.sh`` selects this module when the launch carries
``GRIP_REA_SANDBOX=1``. Claude stays outside the sandbox. The REA child gets an
allowlisted environment, no external outbound network, and one writable output
folder. Local analysis providers remain reachable on localhost. This is a write
and network boundary, not read confinement: environment scrubbing removes
inherited variables, but the child can still read anything its macOS user can.

The default output is ``$XDG_DATA_HOME/grip-rea/research``, or
``~/.local/share/grip-rea/research``. ``GRIP_REA_OUTPUT_DIR`` overrides it. This
module creates the folder and changes only the child's working directory and
environment. There is no non-macOS fallback: a requested sandbox either starts
or the launcher fails closed.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "mcp-servers" / "rea" / "research.sbpl"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
OUTPUT_ENV = "GRIP_REA_OUTPUT_DIR"
_SAFE_PATH = re.compile(r'/[^"\\\n]*\Z')
_SAFE_ENV_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_ENV_PASSTHROUGH = (
    "REA_MCP_INPUT_SCHEMA_PROFILE",
    "JAVA_HOME",
    "JDK_HOME",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
    "GHIDRA_HOME",
    "GHIDRA_INSTALL_DIR",
    "IDA_HOME",
)


class ReaSandboxError(RuntimeError):
    """A sandbox prerequisite or output folder is unsafe or unavailable."""


def resolve_output_dir(environ: Mapping[str, str]) -> Path:
    """Resolve the dedicated output folder and reject a broad write scope."""
    home = Path(environ.get("HOME") or str(Path.home())).expanduser().resolve()
    configured = (environ.get(OUTPUT_ENV) or "").strip()
    if configured:
        raw = Path(configured).expanduser()
    elif environ.get("XDG_DATA_HOME"):
        raw = Path(environ["XDG_DATA_HOME"]).expanduser() / "grip-rea" / "research"
    else:
        raw = home / ".local" / "share" / "grip-rea" / "research"
    output = (Path.cwd() / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if output == Path(output.anchor) or output == home or output in home.parents:
        raise ReaSandboxError(f"refusing a broad REA output folder: {output}")
    # Cover both this checkout and the canonical shared-tree aliases. A worktree
    # launcher must not grant writes to ~/.claude merely because ROOT differs.
    grip_roots = {ROOT.resolve(), (home / ".claude").resolve(), (home / ".grip").resolve()}
    if any(output == root or output in root.parents or root in output.parents
           for root in grip_roots):
        raise ReaSandboxError(f"refusing REA output inside or containing the GRIP tree: {output}")
    if not _SAFE_PATH.fullmatch(str(output)):
        raise ReaSandboxError(f"output folder is not usable in a sandbox profile: {output!s}")
    return output


def prepare_output_dir(output: Path) -> None:
    """Create the output, private home and temporary folders for the child."""
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not output.is_dir():
        raise ReaSandboxError(f"REA output path is not a folder: {output}")
    (output / ".home").mkdir(mode=0o700, exist_ok=True)
    (output / "tmp").mkdir(mode=0o700, exist_ok=True)


def child_env(parent: Mapping[str, str], *, output: Path, rea_path: Path) -> dict[str, str]:
    """Build the child's whole environment without inheriting credentials."""
    rea_dir = str(rea_path.parent)
    # Keep the resolved REA installation and fixed system locations only. An
    # inherited PATH can contain a caller-writable or current-directory entry.
    path = ":".join(dict.fromkeys([rea_dir, *_SAFE_ENV_PATH.split(":")]))
    env = {
        "PATH": path,
        "HOME": str(output / ".home"),
        "TMPDIR": f"{output / 'tmp'}{os.sep}",
        "LANG": parent.get("LANG") or "en_US.UTF-8",
        "LC_ALL": parent.get("LC_ALL") or "en_US.UTF-8",
        "XDG_CONFIG_HOME": str(output / ".xdg" / "config"),
        "XDG_CACHE_HOME": str(output / ".xdg" / "cache"),
        "XDG_DATA_HOME": str(output / ".xdg" / "data"),
        "REA_OUTPUT_DIR": str(output),
    }
    env.update({key: parent[key] for key in _ENV_PASSTHROUGH if parent.get(key)})
    return env


def sandbox_argv(rea_path: Path, output: Path) -> list[str]:
    """The exact sandbox-exec invocation; no shell interprets the output path."""
    return [
        str(SANDBOX_EXEC),
        "-f", str(PROFILE),
        "-D", f"REA_OUTPUT_DIR={output}",
        str(rea_path), "mcp",
    ]


def run(rea: Path) -> None:
    """Replace this process with sandboxed ``rea mcp``, or raise before exec."""
    if sys.platform != "darwin":
        raise ReaSandboxError("GRIP_REA_SANDBOX=1 requires macOS sandbox-exec")
    if not SANDBOX_EXEC.is_file():
        raise ReaSandboxError(f"missing {SANDBOX_EXEC}; unsandboxed fallback is disabled")
    if not PROFILE.is_file():
        raise ReaSandboxError(f"missing sandbox profile: {PROFILE}")
    rea_path = rea.expanduser().resolve()
    if not rea_path.is_file() or not os.access(rea_path, os.X_OK):
        raise ReaSandboxError(f"REA executable is not usable: {rea_path}")
    output = resolve_output_dir(os.environ)
    prepare_output_dir(output)
    argv = sandbox_argv(rea_path, output)
    env = child_env(os.environ, output=output, rea_path=rea_path)
    try:
        if not output.is_dir():
            raise ReaSandboxError(f"REA output folder is unavailable after preparation: {output}")
        os.chdir(output)
        os.execvpe(argv[0], argv, env)
    except ReaSandboxError:
        raise
    except OSError as exc:
        raise ReaSandboxError(f"could not launch sandboxed REA: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("rea", type=Path, help="absolute path to the REA executable")
    args = parser.parse_args(argv)
    try:
        run(args.rea)
    except (ReaSandboxError, OSError) as exc:
        print(f"ERROR: REA research sandbox: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
