#!/usr/bin/python3 -I
"""offsite_vault -- a second copy of the off-machine backup that only a signed list can change.

The off-machine backup arrives in a folder on a server. Encryption stops an intruder from reading it, and does
nothing against deleting it. V>> asked for three things on 5 December 2026: somebody who breaks into the server
must not be able to wipe the backups; a file he deletes is kept for 30 days and then goes; and a sensitive file
can be erased from every copy at once, by him alone.

The machine that makes the backup signs a list of every file that belongs to it. This program runs as root on the
server, from a systemd timer, and keeps a vault that no other account can change:

- **What the list names, the vault keeps.** Each file is copied out of the delivery folder, its SHA-256 is computed
  on the copy, and the copy stays only when the digest is the one on the list. It is then made immutable, so even
  root's own ``rm`` fails on it. A file on the list is never overwritten and never removed.
- **What leaves the list goes after a delay** (``delay_days``), counted by this server's clock. An intruder cannot
  sign a list, so whatever he deletes stays in the vault and raises an alarm. When an unusually large part of the
  backup leaves the list, nothing goes until the owner approves it.
- **The owner's own order removes at once.** An erase order is signed with another key, which the owner has to
  approve every time. It is carried out only after the vault holds everything on a list made after the erasure.
- **The delivery folder is read as hostile.** No link is followed at any step of a path, only plain files are read,
  and nothing is read that a signed list does not name. The status file holds counts and fixed sentences.

What it cannot do: somebody with root on this machine can undo all of it. A copy on another machine, which this
one cannot log in to, covers that. It runs this same program (docs/offsite-vault.md).

    grip-offsite-vault sync     bring the vault in line with the newest signed list (what the timer runs)
    grip-offsite-vault status   print the status; exit 1 on an alarm or when the last run is too old

Standard library and ``ssh-keygen`` only. It is installed as one root-owned file, outside every folder that another
account can write.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ModuleNotFoundError:  # Windows: the vault runs on Linux, and on a Mac for a second copy, never there
    fcntl = None

CHUNK = 1 << 20
DAY = 86400
VERIFY_EVERY_S = 7 * DAY
#: A difference younger than this is a backup, a clean-up or an upload that is still going on, not an alarm.
PATIENCE_S = 3 * 3600
STALE_RUN_S = 2 * 3600
MAX_DOCUMENT = 64 << 20
MAX_CANDIDATES = 20
KEEP_LISTS = 60
#: Who may sign what. The names are those in the signers file, and each key is bound there to its one purpose.
SIGNER = {"inventory": "backup-machine", "erase": "owner"}
DEFAULTS = {"delay_days": 7.0, "max_leaving": 0.2, "stale_days": 4.0, "max_bytes": 200 << 30,
            "min_free_bytes": 50 << 30, "max_seconds": 5400}

_DOCUMENT = re.compile(r"(inventory|erase)-([1-9][0-9]{9})\.json")
_PATH = re.compile(r"(?!\.)(?!.*/\.)[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{1,100}){0,4}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_FS_IOC_GETFLAGS, _FS_IOC_SETFLAGS, _FS_IMMUTABLE = 0x80086601, 0x40086602, 0x10  # linux/fs.h


class Full(Exception):
    """The vault, the disk or this run has no room for another file. Nothing is ever removed to make room."""


class Invalid(Exception):
    """A signed document that does not say what such a document has to say."""


class CannotVerify(Exception):
    """This machine cannot check a signature at all: ssh-keygen is missing, or the drop to "nobody" is refused. Never
    the same thing as a bad signature, which is what it silently looked like on 5 December 2026: the sandbox held back
    the power to switch users, every signature failed, and the vault took no list."""


#: A signature this program checks at the start of every run, so that a checker that cannot work, or that says yes to
#: everything, raises an alarm instead of quietly refusing every list. The private half was destroyed after signing.
_SELF_CHECK_KEY = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFr0TUrJFzSD/YKe3xl18tzXW6ZtuJzOXI9pPglLHOOB "
                   "grip-vault-self-check")
_SELF_CHECK_MESSAGE = b"grip-offsite-vault checks that its signature checker works\n"
_SELF_CHECK_SIGNATURE = b"""-----BEGIN SSH SIGNATURE-----
U1NIU0lHAAAAAQAAADMAAAALc3NoLWVkMjU1MTkAAAAgWvRNSskXNIP9gp7fGXXy3Ndbpm
24nM5cj2k+CUsc44EAAAAVZ3JpcC12YXVsdC1zZWxmLWNoZWNrAAAAAAAAAAZzaGE1MTIA
AABTAAAAC3NzaC1lZDI1NTE5AAAAQKLh4yt0aRuDxBIExCLCtW0PC17hQP4TeBoL4OPQgM
Bf5U4abaa073e4Ijgsl2VZx31DfKcvG0FyD0LgzWuFeAU=
-----END SSH SIGNATURE-----
"""


# ------------------------------------------------------------------------------------------------ small pieces

def seal(path: str, on: bool = True) -> bool:
    """Make one file immutable, so that not even its owner can remove it, or take that mark off again. False
    where it is not possible. ``chattr +i`` on Linux, ``chflags uchg`` on a Mac."""
    try:
        if fcntl is None:
            return False
        if sys.platform == "darwin":
            os.chflags(path, stat.UF_IMMUTABLE if on else 0, follow_symlinks=False)
            return True
        return _seal_linux(path, on)
    except OSError:
        return False


def _seal_linux(path: str, on: bool) -> bool:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        flags = bytearray(8)
        fcntl.ioctl(fd, _FS_IOC_GETFLAGS, flags, True)
        value = int.from_bytes(flags[:4], sys.byteorder)
        value = value | _FS_IMMUTABLE if on else value & ~_FS_IMMUTABLE
        fcntl.ioctl(fd, _FS_IOC_SETFLAGS, value.to_bytes(8, sys.byteorder))
        return True
    finally:
        os.close(fd)


def open_folder(path: str, start: Optional[int] = None) -> int:
    """A descriptor for a folder, refusing a link at EVERY step: whoever owns the delivery folder can swap any
    folder in it for a link to somewhere else. ``path`` is absolute, or relative to the open folder ``start``."""
    fd = os.open("/", _OPEN_DIR) if start is None else os.dup(start)
    for part in (p for p in path.split("/") if p not in ("", ".")):
        try:
            if part == "..":
                raise NotADirectoryError("a path may not climb")
            deeper = os.open(part, _OPEN_DIR, dir_fd=fd)
        finally:
            os.close(fd)
        fd = deeper
    return fd


def open_plain(folder: int, name: str) -> int:
    """A descriptor for a plain file in an open folder. A link, a pipe or a device raises OSError."""
    fd = os.open(name, _OPEN_FILE, dir_fd=folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a plain file")
    return fd


def read_small(folder: int, name: str, limit: int) -> bytes:
    fd = open_plain(folder, name)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise OSError("larger than such a file can be")
    return data


def _blocks(fd: int) -> Iterator[bytes]:
    block = os.read(fd, CHUNK)
    while block:
        yield block
        block = os.read(fd, CHUNK)


def pour(src: int, out, limit: int) -> Tuple[str, int]:
    """Copy one open file into another; the SHA-256 of what was written, and its size. Stops past ``limit``."""
    digest, size = hashlib.sha256(), 0
    for block in _blocks(src):
        digest.update(block)
        out.write(block)
        size += len(block)
        if size > limit:
            break
    out.flush()
    os.fsync(out.fileno())
    return digest.hexdigest(), size


def digest_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in _blocks(fh.fileno()):
            digest.update(block)
    return digest.hexdigest()


def sync_folder(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_state(path: str, data: object, mode: int = 0o640) -> None:
    """Replace a state file in one step. Only the status file is for everybody: counts, times, fixed sentences."""
    half = f"{path}.half"
    with open(half, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(half, mode)
    os.replace(half, path)
    sync_folder(os.path.dirname(path))


def read_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------------------------- signed documents

@dataclass
class Document:
    """A signed list (``kind`` inventory) or a signed erase order. ``number`` is the second it was signed in, and
    a lower number than the last one is never taken again, so an old list cannot be played back."""
    kind: str
    number: int
    files: Dict[str, Tuple[str, int]] = field(default_factory=dict)  # inventory: path -> (sha-256, size)
    erase: Tuple[str, ...] = ()                                     # erase: the paths that go at once
    after: int = 0                                                  # erase: a list at least this new must be in place


def parse(kind: str, number: int, data: bytes) -> Document:
    """The document in ``data``, or Invalid. A signature says who wrote it, never that it is well formed."""
    try:
        raw = json.loads(data)
        if raw["kind"] != kind or raw["number"] != number or raw["version"] != 1:
            raise Invalid("the document is not the one its name says")
        if kind == "erase":
            paths = tuple(raw["files"])
            after = int(raw["after"])
            ok = bool(paths) and all(isinstance(p, str) and _PATH.fullmatch(p) for p in paths)
            document = Document(kind, number, erase=paths, after=after)
        else:
            files = {path: (entry[0], entry[1]) for path, entry in raw["files"].items()}
            ok = bool(files) and all(_PATH.fullmatch(p) and _entry_ok(e) for p, e in files.items())
            document = Document(kind, number, files=files)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise Invalid(f"unreadable document: {type(exc).__name__}") from exc
    if not ok:
        raise Invalid("a path, a digest or a size is not allowed")
    return document


def _entry_ok(entry: Tuple[object, object]) -> bool:
    digest, size = entry
    return (isinstance(digest, str) and _DIGEST.fullmatch(digest) is not None
            and type(size) is int and size >= 0)  # noqa: E721 -- True is an int, and is not a size


def verified(signers: str, identity: str, namespace: str, data: bytes, signature: bytes) -> bool:
    """Whether ``signature`` is ``identity``'s, over ``data``, for ``namespace``. ``ssh-keygen`` reads the signature as
    an account that owns nothing, because the signature comes from the delivery folder. CannotVerify when the check
    cannot run at all."""
    drop = _nobody() if os.geteuid() == 0 else {}
    try:
        with tempfile.NamedTemporaryFile(suffix=".sig") as fh:
            fh.write(signature)
            fh.flush()
            os.chmod(fh.name, 0o644)
            done = subprocess.run(["/usr/bin/ssh-keygen", "-Y", "verify", "-f", signers, "-I", identity, "-n", namespace,
                                   "-s", fh.name], input=data, capture_output=True, timeout=120,
                                  env={"PATH": "/usr/bin:/bin"}, cwd="/", check=False, **drop)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CannotVerify(f"{type(exc).__name__}, error {getattr(exc, 'errno', None)}") from exc
    return done.returncode == 0


def signature_holds(signers: str, kind: str, data: bytes, signature: bytes) -> bool:
    """Whether the right signer signed ``data`` for this kind of document."""
    return verified(signers, SIGNER[kind], f"grip-vault-{kind}", data, signature)


def checker_works(signers: str = "") -> str:
    """Why this machine cannot be trusted to check a signature, or "" when it can. The built-in signature has to hold,
    the same signature over other words must not, and as root the account that reads signatures has to be left with no
    power at all and be able to read the signers file."""
    try:
        reason = _self_check()
    except OSError as why:  # no room in, or no access to, the temporary folder
        return _cannot(why)
    if not reason and os.geteuid() == 0:
        reason = _nobody_holds_nothing(signers)
    return reason


def _cannot(why: object) -> str:
    return f"the check cannot run ({why})"


def _self_check() -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".signers") as fh:
        fh.write(f'self-check namespaces="grip-vault-self-check" {_SELF_CHECK_KEY}\n')
        fh.flush()
        os.chmod(fh.name, 0o644)
        try:
            good = verified(fh.name, "self-check", "grip-vault-self-check", _SELF_CHECK_MESSAGE, _SELF_CHECK_SIGNATURE)
            bad = verified(fh.name, "self-check", "grip-vault-self-check", b"other words", _SELF_CHECK_SIGNATURE)
        except CannotVerify as why:
            return _cannot(why)
    if not good:
        return "a good signature does not pass the check"
    return "a wrong signature passes the check" if bad else ""


def _nobody_holds_nothing(signers: str) -> str:
    """The account that reads signatures runs with no power, and can read the signers file. Measured on 5 December
    2026: under the service's settings it holds none (its effective, permitted and ambient sets are all zero), because
    Linux clears them when a process leaves user 0. This keeps a later change of systemd or of the unit from undoing
    that quietly."""
    try:
        done = subprocess.run(["/bin/cat", "/proc/self/status", signers or "/dev/null"], capture_output=True, text=True,
                              timeout=60, env={"PATH": "/usr/bin:/bin"}, cwd="/", check=False, **_nobody())
    except (OSError, subprocess.SubprocessError) as why:
        return _cannot(f"{type(why).__name__}, error {getattr(why, 'errno', None)}")
    if done.returncode != 0:
        return "the account that checks signatures cannot read the signers file"
    held = {}
    for line in done.stdout.splitlines():
        name, _, value = line.partition(":")
        if name in ("CapEff", "CapPrm", "CapAmb"):
            held[name] = value.strip()
    if len(held) != 3 or any(_power_held(value) for value in held.values()):
        return "the account that checks signatures still holds powers"
    return ""


def _power_held(value: str) -> bool:
    """Whether one capability set from /proc grants anything. A value that cannot be read, or is missing, counts as
    power held: the safe answer."""
    try:
        return int(value, 16) != 0
    except ValueError:
        return True


def _nobody() -> dict:
    """What ``subprocess`` needs to run a program as the account that owns nothing, on any Unix."""
    import pwd
    nobody = pwd.getpwnam("nobody")
    return {"user": nobody.pw_uid, "group": nobody.pw_gid, "extra_groups": []}


def candidates(folder: int, kind: str, after: int, now: float) -> List[int]:
    """The numbers of the documents of one kind in the delivery folder that are newer than ``after``, the newest
    first. One dated more than a day ahead is ignored: taking it would shut out every later one."""
    found = (_DOCUMENT.fullmatch(name) for name in os.listdir(folder))
    numbers = {int(m.group(2)) for m in found if m is not None and m.group(1) == kind}
    return sorted((n for n in numbers if after < n <= now + DAY), reverse=True)[:MAX_CANDIDATES]


# -------------------------------------------------------------------------------------------------- the vault

class Vault:
    """The folder that nobody else can change. ``backup/`` mirrors the delivery folder, ``signed/`` keeps the
    documents it acted on."""

    def __init__(self, root: str, limits: dict, seal_one: Callable[..., bool] = seal) -> None:
        self.root, self.limits, self.seal = root, limits, seal_one
        self.backup, self.signed, self.incoming = (os.path.join(root, n) for n in ("backup", "signed", ".incoming"))
        for path in (self.backup, self.signed, self.incoming):
            os.makedirs(path, mode=0o750, exist_ok=True)
        for leftover in os.listdir(self.incoming):  # a run that was cut off: our own half-written copy, no backup
            os.unlink(os.path.join(self.incoming, leftover))
        self.deadline = time.monotonic() + limits["max_seconds"]
        self.held: Dict[str, int] = dict(self._walk())
        self.used = sum(self.held.values())

    def _walk(self) -> Iterator[Tuple[str, int]]:
        for folder, _, names in os.walk(self.backup):
            paths = (os.path.join(folder, name) for name in names)
            yield from ((os.path.relpath(p, self.backup), os.lstat(p).st_size) for p in paths)

    def path(self, rel: str) -> str:
        return os.path.join(self.backup, rel)

    def make_room(self, size: int) -> None:
        """Raise Full when ``size`` more bytes would pass a limit."""
        disk = os.statvfs(self.root)
        if self.used + size > self.limits["max_bytes"]:
            raise Full("the vault has reached its size limit")
        if disk.f_bavail * disk.f_frsize - size < self.limits["min_free_bytes"]:
            raise Full("the disk is nearly full")
        if time.monotonic() > self.deadline:
            raise Full("this run has used its time, and the next one goes on")

    def take(self, src: int, rel: str, digest: str, size: int) -> Tuple[bool, bool]:
        """Copy one open delivered file to ``rel``. Whether it was what the signed list says, and whether the copy
        could be made immutable."""
        self.make_room(size)
        half = os.path.join(self.incoming, f"{os.getpid()}.half")
        fd = os.open(half, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o440)
        with os.fdopen(fd, "wb") as out:
            got = pour(src, out, size)
        try:
            if got != (digest, size):
                return False, True
            self._place(half, rel)
        finally:
            os.unlink(half)
        self.held[rel] = size
        self.used += size
        return True, self.seal(self.path(rel))

    def _place(self, half: str, rel: str) -> None:
        final = self.path(rel)
        os.makedirs(os.path.dirname(final), mode=0o750, exist_ok=True)
        os.link(half, final)  # fails when the name is taken: nothing in the vault is ever replaced
        sync_folder(os.path.dirname(final))

    def remove(self, rel: str) -> int:
        """Remove one file. Called from two places only: a delay that has run out, and the owner's signed order."""
        self.seal(self.path(rel), False)
        os.unlink(self.path(rel))
        sync_folder(os.path.dirname(self.path(rel)))
        size = self.held.pop(rel)
        self.used -= size
        return size

    def numbers(self, kind: str) -> List[int]:
        """The numbers of the documents of one kind that this vault acted on, the newest first. The vault's own
        copies are the record: a lost state file never lets an old list be played back."""
        found = (_DOCUMENT.fullmatch(name) for name in os.listdir(self.signed))
        return sorted((int(m.group(2)) for m in found if m is not None and m.group(1) == kind), reverse=True)

    def newest(self, kind: str) -> int:
        return next(iter(self.numbers(kind)), 0)

    def keep_document(self, kind: str, number: int, data: bytes, signature: bytes) -> None:
        """Keep a document this run acts on. The signature goes first, so a document never stands without one."""
        name = f"{kind}-{number}.json"
        self._keep(f"{name}.sig", signature)
        self._keep(name, data)
        for old in self.numbers("inventory")[KEEP_LISTS:]:
            for ending in (".json", ".json.sig"):
                os.unlink(os.path.join(self.signed, f"inventory-{old}{ending}"))

    def _keep(self, name: str, data: bytes) -> None:
        half = os.path.join(self.incoming, "document.half")
        with open(half, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(half, 0o440)
        os.replace(half, os.path.join(self.signed, name))

    def kept_list(self, number: int) -> Optional[Document]:
        """A signed list this vault kept, or None for number 0: no list was ever accepted."""
        if not number:
            return None
        with open(os.path.join(self.signed, f"inventory-{number}.json"), "rb") as fh:
            return parse("inventory", number, fh.read())

    def check(self, files: Dict[str, Tuple[str, int]]) -> Tuple[int, int]:
        """Read every file again: how many no longer match the signed list, and how many are not immutable (a run
        that was cut off between placing a file and marking it left one unmarked)."""
        damaged = sum(1 for rel in self.held if rel in files and not self._matches(rel, files[rel][0]))
        return damaged, sum(1 for rel in self.held if not self.seal(self.path(rel)))

    def _matches(self, rel: str, digest: str) -> bool:
        try:
            return digest_of(self.path(rel)) == digest
        except OSError:  # removed or made unreadable by hand since this run began
            return False


# --------------------------------------------------------------------------------------------------- one run

@dataclass
class Tally:
    """What one run found and did. Counts only: no name and no text from the delivery folder is ever kept here."""
    list_number: int = 0        # the signed list in force, as the second it was signed in
    listed: int = 0
    held: int = 0
    held_bytes: int = 0
    copied: int = 0
    copied_bytes: int = 0
    lacking: int = 0            # on the list, not in the vault and not delivered
    wrong: int = 0              # delivered, and not what the list says
    waiting: int = 0            # on the list, and no room or no time for it in this run
    lost_at_source: int = 0     # in the vault, and deleted or altered where it was delivered
    leaving: int = 0
    leaving_bytes: int = 0
    next_leaves_at: float = 0
    held_back: bool = False     # too much is leaving at once: it waits for the owner
    expired: int = 0
    erased: int = 0
    erase_waiting: int = 0
    damaged: int = 0
    unsealed: int = 0
    stopped: str = ""
    cannot_verify: str = ""     # why no signature can be checked here: no new list and no erase order is taken

    @property
    def complete(self) -> bool:
        return self.listed > 0 and not (self.lacking or self.wrong or self.waiting)


class Keeper:
    """One vault on one machine: its delivery folder, its signers, its state and its status file."""

    def __init__(self, config: dict, seal_one: Callable[..., bool] = seal,
                 now: Callable[[], float] = time.time) -> None:
        self.delivery, self.root, self.signers = config["delivery"], config["vault"], config["signers"]
        self.state_dir = config.get("state", "/var/lib/grip-offsite-vault")
        self.limits = {key: type(value)(config.get(key, value)) for key, value in DEFAULTS.items()}
        self.seal, self.now = seal_one, now
        if not all(p.startswith("/") for p in (self.delivery, self.root, self.signers, self.state_dir)):
            raise ValueError("delivery, vault, signers and state need absolute paths")

    def file(self, name: str) -> str:
        return os.path.join(self.state_dir, name)

    # -- the signed documents

    def _signed_folder(self) -> Optional[int]:
        try:
            return open_folder(os.path.join(self.delivery, "signed"))
        except OSError:
            return None

    def _document(self, folder: int, kind: str, number: int) -> Optional[Tuple[Document, bytes, bytes]]:
        name = f"{kind}-{number}.json"
        try:
            data, signature = read_small(folder, name, MAX_DOCUMENT), read_small(folder, f"{name}.sig", 8192)
            return (parse(kind, number, data), data, signature) if signature_holds(
                self.signers, kind, data, signature) else None
        except (OSError, Invalid, subprocess.SubprocessError):
            return None

    def _newer(self, kind: str, after: int) -> Iterator[Tuple[Document, bytes, bytes]]:
        """The valid signed documents of one kind that are newer than ``after``, the newest first."""
        folder = self._signed_folder()
        if folder is None:
            return
        try:
            for number in candidates(folder, kind, after, self.now()):
                found = self._document(folder, kind, number)
                if found is not None:
                    yield found
        finally:
            os.close(folder)

    def list_in_force(self, vault: Vault, look: bool = True) -> Optional[Document]:
        """The newest valid signed list: a newer one from the delivery folder, else the one the vault kept. A list
        that gives a known path other content is passed over: what a path holds never changes, so that a listed
        file can never be replaced. New content needs a new path, as restic's own names already have."""
        kept = vault.kept_list(vault.newest("inventory"))
        for document, data, signature in self._newer("inventory", kept.number if kept else 0) if look else ():
            if kept is None or all(kept.files.get(rel, entry) == entry for rel, entry in document.files.items()):
                vault.keep_document("inventory", document.number, data, signature)
                return document
        return kept

    # -- filling the vault

    def fill(self, vault: Vault, files: Dict[str, Tuple[str, int]], tally: Tally) -> None:
        """Copy every file on the list that the vault lacks, and see whether the delivery folder still has the rest."""
        folders: Dict[str, Optional[int]] = {}
        try:
            for rel in sorted(files):
                parent, name = os.path.split(rel)
                if parent not in folders:
                    folders[parent] = self._open_delivered(parent)
                self._one(vault, (folders[parent], name, rel), files[rel], tally)
        finally:
            for fd in (f for f in folders.values() if f is not None):
                os.close(fd)

    def _open_delivered(self, parent: str) -> Optional[int]:
        try:
            return open_folder(os.path.join(self.delivery, parent))
        except OSError:
            return None

    def _one(self, vault: Vault, where: Tuple[Optional[int], str, str], entry: Tuple[str, int], tally: Tally) -> None:
        folder, name, rel = where
        try:
            src = open_plain(folder, name) if folder is not None else -1
        except OSError:
            src = -1
        try:
            if rel in vault.held:
                tally.lost_at_source += src < 0 or os.fstat(src).st_size != entry[1]
            elif src < 0:
                tally.lacking += 1
            else:
                self._take(vault, src, rel, entry, tally)
        finally:
            if src >= 0:
                os.close(src)

    def _take(self, vault: Vault, src: int, rel: str, entry: Tuple[str, int], tally: Tally) -> None:
        if tally.stopped:
            tally.waiting += 1
            return
        try:
            right, sealed = vault.take(src, rel, *entry)
        except Full as why:
            tally.stopped = str(why)
            tally.waiting += 1
            return
        except OSError as why:  # a full disk, or a path that a folder in the vault already takes
            tally.stopped = f"the vault could not write a file ({type(why).__name__}, error {why.errno})"
            tally.waiting += 1
            return
        tally.wrong += not right
        tally.copied += right
        tally.copied_bytes += entry[1] if right else 0
        tally.unsealed += not sealed

    # -- the two ways out

    def obey(self, vault: Vault, state: dict, current: Document, tally: Tally) -> None:
        """Carry out the owner's erase orders, the oldest first. Each waits until a list made after the erasure is
        in force and the vault holds all of it, so an erasure never takes the last copy of anything else."""
        for order, data, signature in reversed(list(self._newer("erase", vault.newest("erase")))):
            if current.number < order.after or not tally.complete or set(order.erase) & set(current.files):
                tally.erase_waiting += 1
                return
            gone = [vault.remove(rel) for rel in order.erase if rel in vault.held]
            vault.keep_document("erase", order.number, data, signature)
            state.setdefault("receipts", []).append(
                {"order": order.number, "at": self.now(), "files": len(gone), "bytes": sum(gone)})
            tally.erased += len(gone)

    def let_go(self, vault: Vault, state: dict, current: Document, tally: Tally) -> None:
        """Start, stop and finish the delay of every file that is no longer on the list."""
        since, now, delay = state.get("leaving", {}), self.now(), self.limits["delay_days"] * DAY
        leaving = {rel: since.get(rel, now) for rel in vault.held if rel not in current.files}
        tally.leaving_bytes = sum(vault.held[rel] for rel in leaving)
        tally.held_back = tally.leaving_bytes > self.limits["max_leaving"] * vault.used
        due = [rel for rel, start in leaving.items() if now - start >= delay]
        for rel in due if tally.complete and not tally.held_back else []:
            vault.remove(rel)
            del leaving[rel]
            tally.expired += 1
        state["leaving"], tally.leaving = leaving, len(leaving)
        tally.next_leaves_at = min(leaving.values(), default=-delay) + delay

    # -- one run

    def sync(self) -> dict:
        """Bring the vault in line with the newest signed list. Returns the status, which is also written."""
        state, tally = read_state(self.file("state.json")), Tally()
        vault = Vault(self.root, self.limits, self.seal)
        tally.cannot_verify = checker_works(self.signers)
        try:
            current = self.list_in_force(vault, look=not tally.cannot_verify)
        except CannotVerify as why:
            tally.cannot_verify, current = _cannot(why), self.list_in_force(vault, look=False)
        if current is not None:
            tally.list_number, tally.listed = current.number, len(current.files)
            self.fill(vault, current.files, tally)
            self._obey_if_possible(vault, state, current, tally)
            self.let_go(vault, state, current, tally)
            if self.now() - state.get("verified_at", 0) > VERIFY_EVERY_S:
                tally.damaged, tally.unsealed = vault.check(current.files)
                state["verified_at"] = self.now()
        tally.held, tally.held_bytes = len(vault.held), vault.used
        self._remember_differences(state, tally)
        write_state(self.file("state.json"), state)
        return self._report(state, tally)

    def _obey_if_possible(self, vault: Vault, state: dict, current: Document, tally: Tally) -> None:
        """Erase orders need a working checker: without one, none is read, and the alarm says why."""
        if tally.cannot_verify:
            return
        try:
            self.obey(vault, state, current, tally)
        except CannotVerify as why:
            tally.cannot_verify = _cannot(why)

    def _remember_differences(self, state: dict, tally: Tally) -> None:
        """Since when the vault has lacked something, and since when the delivery folder has."""
        for key, wrong in (("lacking_since", not tally.complete), ("lost_since", tally.lost_at_source > 0),
                           ("erase_since", tally.erase_waiting > 0)):
            state[key] = (state.get(key) or self.now()) if wrong else 0

    def _report(self, state: dict, tally: Tally) -> dict:
        alarms = alarms_for(tally, state, self.limits, self.now())
        status = {"version": 1, "finished_at": self.now(), "verdict": "ALARM" if alarms else "OK", "alarms": alarms,
                  "complete": tally.complete, "verified_at": state.get("verified_at", 0),
                  "receipts": state.get("receipts", []), **asdict(tally)}
        write_state(self.file("status.json"), status, 0o644)
        return status


def alarms_for(t: Tally, state: dict, limits: dict, now: float) -> List[str]:
    """What a person has to know, in fixed sentences with counts in them."""
    broken = [f"The vault cannot check signatures on this server: {t.cannot_verify}. It takes no new list and no erase "
              "order until that is fixed."] if t.cannot_verify else []
    if not t.listed:
        return broken + ["No signed list has arrived yet, so the vault protects nothing."]
    age, part = (now - t.list_number) / DAY, 100 * t.leaving_bytes / max(t.held_bytes, 1)
    late = {key: bool(state.get(key)) and now - state[key] > PATIENCE_S
            for key in ("lacking_since", "lost_since", "erase_since")}
    found = [
        (age > limits["stale_days"], f"The newest signed list is {age:.0f} days old. No backup has finished since."),
        (late["lost_since"] and t.lost_at_source,
         f"{t.lost_at_source} backup file(s) were deleted or changed in size where they were delivered. The vault "
         "still has them. Find out who did that."),
        (late["lacking_since"] and t.lacking, f"{t.lacking} file(s) on the signed list never reached the vault."),
        (t.wrong, f"{t.wrong} delivered file(s) are not what the signed list says, so the vault did not take them."),
        (late["lacking_since"] and t.stopped, f"{t.waiting} file(s) are NOT in the vault yet, because {t.stopped}."),
        (t.held_back, f"{part:.0f}% of the backup is no longer on the signed list. That is unusually much, so "
                      "nothing is removed until the owner approves it."),
        (late["erase_since"], "An erase order of the owner is waiting: the signed list still names a file in it, or "
                              "the vault does not hold the whole list yet."),
        (t.damaged, f"{t.damaged} file(s) inside the vault no longer match the signed list. Check the disk."),
        (t.unsealed, f"{t.unsealed} file(s) in the vault could not be made immutable."),
    ]
    return broken + [text for wrong, text in found if wrong]


def summary(status: dict) -> str:
    """One line for the journal and for a person."""
    if not status:
        return "NO STATUS: there has been no run yet"
    text = (f"{status['verdict']} | {status['held']} files, {status['held_bytes'] / 1e9:.2f} GB held, "
            f"{status['copied']} new, {status['leaving']} leaving, {status['expired'] + status['erased']} removed")
    return " | ".join([text] + status["alarms"])


def run_sync(keeper: Keeper) -> int:
    os.makedirs(keeper.root, mode=0o750, exist_ok=True)
    os.makedirs(keeper.state_dir, mode=0o755, exist_ok=True)
    with open(os.path.join(keeper.root, ".lock"), "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is busy")
            return 0
        status = keeper.sync()
    print(summary(status))
    return 0 if status["verdict"] == "OK" else 1


def run_status(keeper: Keeper) -> int:
    status = read_state(keeper.file("status.json"))
    age = keeper.now() - status.get("finished_at", 0)
    print(summary(status))
    if status and age > STALE_RUN_S:
        print(f"the last finished run is {age / 3600:.1f} hours old")
    return 0 if status.get("verdict") == "OK" and age <= STALE_RUN_S else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="grip-offsite-vault", description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--config", default="/etc/grip-offsite-vault.json")
    parser.add_argument("command", choices=("sync", "status"))
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as fh:
        keeper = Keeper(json.load(fh))
    return run_sync(keeper) if args.command == "sync" else run_status(keeper)


if __name__ == "__main__":
    sys.exit(main())
