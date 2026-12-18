"""The settings of the off-machine backup: one untracked file for each computer.

``config/offsite-backup.local.json`` names the repository, the keys and the sets of folders. It is never committed:
``config/offsite-backup.example.json`` shows its shape with obvious fakes. ``lib/offsite_backup.py`` reads it here.
"""

from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from claude_dir import get_claude_dir  # noqa: E402

FILE_NAME = "offsite-backup.local.json"
PASSWORD_FILE = "~/.config/grip-offsite-backup/restic-password"
LIST_KEY = "~/.config/grip-offsite-backup/list-key"  # signs the list the vault keeps, unattended (docs/offsite-vault.md)
OWNER_KEY = "~/.config/grip-offsite-backup/owner-key"  # signs erase orders; its passphrase is in the keychain
KEEP_DAYS = 23  # with the vault's 7, a deleted file stays 30 days
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class SettingsError(ValueError):
    """The settings file cannot be used as it is. The message says what to change."""


@dataclass(frozen=True)
class Schedule:
    """How often a set is copied, and when a copy is too old."""

    minutes: tuple[int, ...]  # of every hour, when launchd starts the job
    due_after_h: float  # a scheduled run does nothing while the last proved copy is younger than this
    alarm_after_h: float  # a short time offline is no alarm until the last proved copy is this old


#: A daily set is looked at every quarter of an hour, so a copy that was missed (the Mac was shut, the line was down) or
#: cut off is made or finished at the next chance, not on the next day.
SCHEDULES = {
    "hour": Schedule(minutes=(10,), due_after_h=0, alarm_after_h=26),
    "day": Schedule(minutes=(5, 20, 35, 50), due_after_h=20, alarm_after_h=50),
}


def home() -> Path:
    return Path.home().resolve()


@dataclass(frozen=True)
class Source:
    """A folder or a file to copy, with every link in its path followed."""

    path: Path
    optional: bool = False  # it may be absent: the folder for idea lists that could not be saved in their own place

    @property
    def argument(self) -> str:
        """How restic is told about it: from the home folder, so a restore shows the same layout on any computer."""
        try:
            return self.path.relative_to(home()).as_posix()
        except ValueError:
            return self.path.as_posix()

    @property
    def stored(self) -> str:
        """Where it is inside a snapshot."""
        return "/" + self.argument.lstrip("/")

    def holds(self, stored_path: str) -> bool:
        return stored_path == self.stored or stored_path.startswith(self.stored + "/")


@dataclass(frozen=True)
class BackupSet:
    name: str
    sources: tuple[Source, ...]
    every: str = "day"
    watch: bool = False
    upload_limit_kib: Optional[int] = None

    @property
    def schedule(self) -> Schedule:
        return SCHEDULES[self.every]

    def present(self) -> list[Source]:
        return [s for s in self.sources if s.path.exists()]

    def missing(self) -> list[Source]:
        return [s for s in self.sources if not s.optional and not s.path.exists()]

    def source_of(self, stored_path: str) -> Optional[Source]:
        return next((s for s in self.sources if s.holds(stored_path)), None)


@dataclass(frozen=True)
class Settings:
    repository: str
    password_file: Path
    identity_file: Path
    recipients: tuple[str, ...] = ()
    machine: str = ""
    sets: tuple[BackupSet, ...] = ()
    list_key: Path = Path(LIST_KEY).expanduser()
    owner_key: Path = Path(OWNER_KEY).expanduser()
    keep_days: int = KEEP_DAYS
    vault_status: Optional[str] = None  # the vault's status file on the server, read over ssh
    vault_signers: Optional[str] = None  # the vault's signers file: erase checks the owner key against it
    read_back_parts: int = 30  # each daily check reads one of this many parts of the stored data

    def named(self, name: str) -> BackupSet:
        found = next((s for s in self.sets if s.name == name), None)
        if found is None:
            raise SettingsError(f"there is no set {name!r}; the settings name: {', '.join(s.name for s in self.sets)}")
        return found


def path() -> Path:
    return get_claude_dir() / "config" / FILE_NAME


def load(to_copy: bool = True) -> Settings:
    """Read the settings. Getting files back needs only the repository and a private key, so ``to_copy=False`` asks no
    more than that; making copies needs the public keys, a name for this computer and the sets too."""
    raw = _read(path())
    settings = Settings(
        repository=_repository(raw),
        password_file=Path(raw.get("password_file") or PASSWORD_FILE).expanduser(),
        identity_file=Path(_text(raw, "identity_file")).expanduser(),
        recipients=_recipients(raw, to_copy),
        machine=_text(raw, "machine") if to_copy else str(raw.get("machine") or ""),
        sets=_sets(raw, to_copy),
        list_key=Path(raw.get("list_key") or LIST_KEY).expanduser(),
        owner_key=Path(raw.get("owner_key") or OWNER_KEY).expanduser(),
        keep_days=_whole_number(raw, "keep_days", KEEP_DAYS),
        vault_status=raw.get("vault_status") or None,
        vault_signers=raw.get("vault_signers") or None,
        read_back_parts=_whole_number(raw, "read_back_parts", 30),
    )
    _refuse_a_copy_of_the_copy(settings)
    return settings


def _read(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SettingsError(f"not set up on this computer: there is no config/{FILE_NAME}. docs/offsite-backup.md "
                            "says how to make one.") from exc
    except json.JSONDecodeError as exc:
        raise SettingsError(f"config/{FILE_NAME} is not valid JSON ({exc.msg}, line {exc.lineno})") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"config/{FILE_NAME} must hold a JSON object")
    return data


def _text(raw: dict, key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"config/{FILE_NAME} needs a value for '{key}'")
    return value.strip()


def _number(raw: dict, key: str, default: float) -> float:
    value = raw.get(key, default)
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
            or (isinstance(value, float) and not math.isfinite(value))):
        raise SettingsError(f"'{key}' must be a number above zero")
    return value


def _whole_number(raw: dict, key: str, default: int) -> int:
    """A whole number, at least one. keep_days goes to restic's --keep-within as whole days, and read_back_parts is
    the N of "one part in N", so int() would turn 0.5 into 0: no days kept, or a check that cannot run."""
    value = _number(raw, key, default)
    if value < 1 or value != int(value):
        raise SettingsError(f"'{key}' must be a whole number, at least 1")
    return int(value)


def _repository(raw: dict) -> str:
    """``sftp:HOST:FOLDER`` or a folder on this computer. Other kinds restic knows have no place for the key file."""
    value = _text(raw, "repository")
    if value.startswith("sftp:"):
        parts = value.split(":")
        if len(parts) != 3 or not parts[1] or not parts[2].strip("/") or parts[1].startswith(("/", "-")):
            raise SettingsError("'repository' must look like sftp:HOST:FOLDER/NAME")
        return value.rstrip("/")
    folder = Path(value).expanduser()
    if re.match(r"^[a-z0-9]+:", value) or not folder.is_absolute():
        raise SettingsError("'repository' must be sftp:HOST:FOLDER/NAME, or the full path of a folder")
    return str(folder)


def _recipients(raw: dict, to_copy: bool) -> tuple[str, ...]:
    keys = raw.get("recipients") or []
    if not isinstance(keys, list) or not all(isinstance(k, str) and k.strip() for k in keys):
        raise SettingsError("'recipients' must be a list of public keys")
    if to_copy and not keys:
        raise SettingsError("'recipients' is empty, so no other computer could ever open the copies; nothing was sent")
    return tuple(k.strip() for k in keys)


def _sets(raw: dict, to_copy: bool) -> tuple[BackupSet, ...]:
    table = raw.get("sets") or {}
    if not isinstance(table, dict):
        raise SettingsError("'sets' must be an object: the name of each set, then its settings")
    if to_copy and not table:
        raise SettingsError("no sets are named, so there is nothing to copy")
    return tuple(_one_set(name, entry) for name, entry in table.items())


def _one_set(name: str, entry: object) -> BackupSet:
    if not _SAFE_NAME.match(name) or not isinstance(entry, dict):
        raise SettingsError(f"set {name!r} needs a name of letters, digits, '_' or '-', and its settings as an object")
    every = entry.get("every", "day")
    if every not in SCHEDULES:
        raise SettingsError(f"set {name!r}: 'every' is {' or '.join(map(repr, SCHEDULES))}, not {every!r}")
    limit = entry.get("upload_limit_kib")
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
        raise SettingsError(f"set {name!r}: 'upload_limit_kib' is a whole number of KiB in a second")
    sources = [*_sources(name, entry, "paths", False), *_sources(name, entry, "optional_paths", True)]
    if not any(not s.optional for s in sources):
        raise SettingsError(f"set {name!r} needs a non-empty list of 'paths'")
    _refuse_overlap(name, sources)
    return BackupSet(name, tuple(sources), every, bool(entry.get("watch", False)), limit)


def _sources(name: str, entry: dict, key: str, optional: bool) -> list[Source]:
    listed = entry.get(key) or []
    if not isinstance(listed, list) or not all(isinstance(p, str) and p.strip() for p in listed):
        raise SettingsError(f"set {name!r}: '{key}' must be a list of paths")
    return [Source(_resolved(p), optional) for p in listed]


def _resolved(text: str) -> Path:
    """A path without a leading / or ~ is inside the GRIP folder. Links are followed: a link would hold no files."""
    given = Path(text).expanduser()
    return (given if given.is_absolute() else get_claude_dir() / given).resolve()


def _refuse_overlap(name: str, sources: list[Source]) -> None:
    ordered = sorted(sources, key=lambda s: s.path.parts)
    for outer, inner in zip(ordered, ordered[1:]):
        if inner.path.is_relative_to(outer.path):
            raise SettingsError(f"set {name!r}: {inner.path} is inside {outer.path}, or is the same; name one of them")


def _refuse_a_copy_of_the_copy(settings: Settings) -> None:
    if settings.repository.startswith("sftp:"):
        return
    repository = Path(settings.repository).resolve()
    if any(repository.is_relative_to(s.path) for one in settings.sets for s in one.sources):
        raise SettingsError("'repository' is inside a folder that is copied, so each copy would hold the ones before it")
