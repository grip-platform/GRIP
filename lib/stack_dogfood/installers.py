"""Install strategies for wiring a product into a harness.

Four generic, complete strategies the product adapters parameterise:

* :func:`cli_target`   — a harness with an ``mcp add`` style CLI (codex, gemini,
  hermes, amp, grok, qwen). Probe by listing; install by adding.
* :func:`listed_json_target` — a harness that lists its servers with a CLI but
  takes a new local one only in its JSON config (opencode). Probe by listing;
  install by the same write json_target makes.
* :func:`json_target`  — a harness configured by a JSON file (cursor,
  claude-desktop). Probe by key presence; install by a backed-up, atomic,
  mode-preserving write.
* :func:`which_target` — a binary that must be on PATH (the happi runtime).
  Probe only; its install is a documented external step, so no auto-install.

A :class:`Target` carries the probe and the optional install for one harness. A
``None`` install means the harness is probe-only, which is honest: the framework
reports MISSING and names the step, rather than pretending to install.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .model import Status
from .run import TIMEOUT_MISSING, Result, run


@dataclass(frozen=True)
class Target:
    """One harness: how to probe it, and (optionally) how to install into it."""

    harness: str
    probe: Callable[[], "tuple[Status, str]"]
    install: Optional[Callable[[], Result]] = None


def _read_listing(text, harness, token, disabled_token) -> "tuple[Status, str]":
    """A row that names ``token`` counts as registered, unless every such row
    also carries ``disabled_token``. hermes saves a server whose connection
    failed as disabled and still lists its name, so the name alone is no proof."""
    rows = [line.lower() for line in text.splitlines() if token.lower() in line.lower()]
    if not rows:
        return Status.MISSING, f"{token} absent from {harness}"
    if disabled_token and all(disabled_token.lower() in row for row in rows):
        return Status.MISSING, f"{token} present but disabled in {harness}"
    return Status.REGISTERED, f"{token} present in {harness}"


def _absent_but_configured(listing: str, token: str, config_path: str, config_keys) -> bool:
    """True when the listing does not name ``token`` but the harness's own JSON
    config holds one of ``config_keys`` (dotted paths such as "mcp.grasp"). The
    keys match exactly, so a path or another server that merely contains the
    word does not count, and a real missing install still reads MISSING. On
    2026-11-25 three runs of `opencode mcp list` printed 26 bytes (the length of
    "No MCP servers configured") while its config held grasp, and five runs a
    minute later listed grasp (GRIP#9514)."""
    if token.lower() in listing.lower():
        return False
    try:
        data = _read_json(Path(config_path).expanduser())
    except (RuntimeError, ValueError):
        return False
    return data is not None and any(_has(data, key) for key in config_keys)


def _listing_probe(harness, list_argv, present_token, *, timeout, disabled_token="",
                   config_path="", config_keys=()):
    """The probe of a harness that lists its MCP servers with a CLI, run from the
    home folder. cli_target and listed_json_target share it; cli_target's
    docstring says what each argument guards against."""
    home = str(Path.home())

    def probe() -> "tuple[Status, str]":
        res = run(list_argv, timeout=timeout, cwd=home)
        if res.code == TIMEOUT_MISSING:
            return Status.UNKNOWN, f"{harness} CLI not installed"
        if not res.ok:
            return Status.UNKNOWN, f"{harness} list exited {res.code}"
        listing = res.out + res.err
        if config_path and _absent_but_configured(listing, present_token, config_path, config_keys):
            return Status.UNKNOWN, (f"{present_token} is in {config_path} but absent from the "
                                    f"{harness} listing, so the listing is not trusted (GRIP#9514)")
        return _read_listing(listing, harness, present_token, disabled_token)

    return probe


def cli_target(harness, *, list_argv, present_token, add_argv, timeout=20.0,
               add_input="", disabled_token="", config_path="", config_keys=()) -> Target:
    """A harness whose MCP servers are listed and added by a CLI.

    Both the listing and the add run from the home folder. The launcher starts
    in the install root, and a CLI whose default scope is the current project
    (gemini) would otherwise register a server for that one folder and then
    report it as present. ``add_input`` answers a prompt that the add asks
    after it connects (hermes), because empty input cancels it with exit 0.
    ``disabled_token`` marks a listed row whose server is saved but disabled.
    ``config_path`` names the harness's JSON config and ``config_keys`` the
    dotted keys that hold the server there: a listing that leaves out a server
    the config holds reads UNKNOWN, never MISSING, because the framework does
    not report a missing install it cannot see.
    """
    home = str(Path.home())
    probe = _listing_probe(harness, list_argv, present_token, timeout=timeout,
                           disabled_token=disabled_token, config_path=config_path,
                           config_keys=config_keys)

    def install() -> Result:
        return run(add_argv, timeout=timeout, input_text=add_input, cwd=home)

    return Target(harness, probe, install)


def listed_json_target(harness, *, list_argv, present_token, config_path, config_keys,
                       entry, timeout=20.0) -> Target:
    """A harness that LISTS its MCP servers with a CLI but takes a new local one
    only in its JSON config file.

    opencode 1.19 is the case (GRIP#10311): ``opencode mcp list`` shows what it
    will load, while ``opencode mcp add`` takes a name and a URL and no command,
    so it printed its help and registered nothing. The probe is cli_target's, so
    a listing that drops a configured server still reads UNKNOWN (GRIP#9514).
    ``entry`` runs at install time, so it sees the harness installed then, and
    returns the dotted key and the value to write, or a failed Result that says
    why nothing was written. The write is json_target's: backed up, atomic, and
    mode-preserving.
    """
    probe = _listing_probe(harness, list_argv, present_token, timeout=timeout,
                           config_path=config_path, config_keys=config_keys)
    path = Path(config_path).expanduser()

    def install() -> Result:
        # The framework installs on UNKNOWN too, and a listing that drops a
        # configured server reads UNKNOWN (GRIP#9514). Writing then would add a
        # second entry under another key, so a config that already holds one is
        # left as it is (AGORA on GRIP#10354).
        data = _read_json(path)
        held = next((key for key in config_keys if _has(data, key)), "")
        if held:
            return Result(("json-set", str(path)), 1, "",
                          f"{path.name} already holds {held}, so nothing was written and no "
                          f"second entry appears; if {harness} does not list grasp, check that "
                          "entry (GRIP#9514 saw a listing drop a configured server)")
        chosen = entry()
        if isinstance(chosen, Result):
            return chosen
        dotted, value = chosen
        return _json_set_atomic(path, dotted, value)

    return Target(harness, probe, install)


def which_target(harness, binary, *, note="") -> Target:
    """A binary that must be on PATH. Probe only — no auto-install."""

    def probe() -> "tuple[Status, str]":
        path = shutil.which(binary)
        if path:
            return Status.REGISTERED, path
        return Status.MISSING, note or f"{binary} not on PATH"

    return Target(harness, probe, None)


def json_target(harness, *, config_path, dotted_key, value) -> Target:
    """A harness configured by a JSON file at ``config_path``."""

    path = Path(config_path).expanduser()

    def probe() -> "tuple[Status, str]":
        data = _read_json(path)
        if data is None:
            return Status.UNKNOWN, f"{path} not present or unreadable"
        if _has(data, dotted_key):
            return Status.REGISTERED, f"{dotted_key} set in {path.name}"
        return Status.MISSING, f"{dotted_key} absent from {path.name}"

    def install() -> Result:
        return _json_set_atomic(path, dotted_key, value)

    return Target(harness, probe, install)


def _read_json(path: Path):
    """The JSON at ``path``, or None when it cannot be read or parsed. ValueError
    covers both a JSONDecodeError and the UnicodeDecodeError a non-UTF-8 byte
    raises; catching only the first let a probe or an install raise (AGORA on
    GRIP#10354).

    It is read as UTF-8, which JSON requires (RFC 8259). Under the locale's
    encoding, a valid UTF-8 config with non-ASCII text was refused under an
    ASCII locale and misread under a latin-1 one (GRIP#10355)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _has(data, dotted: str) -> bool:
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def _ensure_branch(data: dict, parts) -> dict:
    """Walk ``parts`` through nested dicts, creating missing levels."""
    cur = data
    for part in parts:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    return cur


def _private_copy(data: bytes, folder: Path, prefix: str, mode: int) -> Path:
    """A new file in ``folder`` holding ``data``. mkstemp creates it readable by
    its owner only, and it takes ``mode`` once the bytes are in it, so a private
    config is never copied into a file other users can read, not even briefly.
    Bytes, not text, so a backup is the original byte for byte under any locale
    (GRIP#10355), and no newline is translated on Windows."""
    fd, name = tempfile.mkstemp(dir=folder, prefix=prefix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(name, mode)
    except BaseException:
        # Whatever stopped the copy, no half-written file is left behind.
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _backup(path: Path, target: Path, mode: int) -> None:
    """Keep a copy of ``target`` beside ``path``, exactly as private as it is.

    A plain write_text made the copy under the umask, so a 0600 config that
    holds provider keys left a 0644 backup other users could read (found by
    Codex on GRIP#10354). The copy sits beside the path that was named, not
    beside a symlink's target, so a symlinked FILE keeps it out of the folder
    the link points into. A symlinked FOLDER does not: the copy then lands in
    the linked folder (tracked in GRIP#10355)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _private_copy(target.read_bytes(), path.parent, f"{path.name}.bak-stack-dogfood-{stamp}-", mode)


def _json_set_atomic(path: Path, dotted: str, value) -> Result:
    """Set ``dotted`` to ``value`` in the JSON at ``path``.

    A ``path`` that is a symlink, such as one into a dotfiles repository, is
    followed: the file it points at is updated and the link stays. Renaming
    over the link itself turned it into a plain file, so later dotfile updates
    never reached the harness (found by Codex on GRIP#10354). The file is
    backed up first, as private as it is. The new text goes into a temporary
    file only its owner can read, takes the original's mode, and is renamed
    over the original (atomic). A new file is readable by its owner only.
    Total: an OS error is an exit-1 Result, never a raised exception.
    """
    argv = ("json-set", str(path), dotted)
    try:
        target = path.resolve()
    except (OSError, RuntimeError) as exc:  # a symlink loop: RuntimeError before Python 3.13
        return Result(argv, 1, "", f"cannot resolve {path.name}: {exc}")
    parts = dotted.split(".")
    if target.exists():
        existing = _read_json(target)
        if not isinstance(existing, dict):
            return Result(argv, 1, "",
                          f"{path.name} exists but is not a readable JSON object; "
                          "refusing to overwrite")
        data = existing
    else:
        data = {}
    _ensure_branch(data, parts[:-1])[parts[-1]] = value
    try:
        if target.exists():
            mode = target.stat().st_mode & 0o7777
            _backup(path, target, mode)
        else:
            mode = 0o600
            target.parent.mkdir(parents=True, exist_ok=True)
        tmp = _private_copy((json.dumps(data, indent=2) + "\n").encode("utf-8"), target.parent,
                            f"{target.name}.tmp-stack-dogfood-", mode)
        try:
            tmp.replace(target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    except OSError as exc:
        return Result(argv, 1, "", str(exc))
    return Result(argv, 0, f"set {dotted} in {path.name}", "")
