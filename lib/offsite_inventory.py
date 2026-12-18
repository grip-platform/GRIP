"""The signed list of the off-machine backup: every file the vault on the server may keep.

The contract is ``docs/offsite-vault.md`` (GRIP#10490). After every backup and every clean-up, and only once
``restic check`` has passed, the backup machine lists the repository's files except its ``locks/``, and the recovery
key beside it. Each path maps to ``[sha-256, size]``. A restic file's name is its SHA-256. ``config`` and the recovery
key are hashed here; the recovery key carries the first 12 hex digits of its digest in its name, because a path never
changes its content. Anything else in the delivery folder (the account's own dotfiles, ``signed/``) is not the
backup's and stays off the list.

The list is signed with ``ssh-keygen -Y sign`` and the machine's own key (``list_key``, no passphrase, unattended),
under the namespace ``grip-vault-inventory``. The ``.sig`` is delivered first, then the ``.json``, each under a name that
begins with a dot and is then renamed into ``signed/``. The last ``KEEP`` lists stay; older ones are removed there.

A file this tool did not put there, or one whose name the vault would refuse, is left off the list and counted: the
vault never takes what the list does not name.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from offsite_restic import Shelf  # noqa: E402

NAMESPACE = "grip-vault-inventory"
KEEP = 10
#: The vault's rule for a path (docs/offsite-vault.md): relative, at most five parts, these characters, no part with a
#: leading dot. A list with one path outside it is refused whole, so such a file is left off instead.
VAULT_PATH = re.compile(r"(?!\.)(?!.*/\.)[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{1,100}){0,4}")
RESTIC_NAME = re.compile(r"[0-9a-f]{64}")
DIGEST_NAMED = re.compile(r"recovery-key-[0-9a-f]{12}\.age")
LIST_NAME = re.compile(r"signed/inventory-([1-9][0-9]{9})\.json(?:\.sig)?")


class InventoryError(RuntimeError):
    """The list could not be made, signed or delivered. Nothing that was there before is changed."""


@dataclass(frozen=True)
class Inventory:
    number: int
    files: dict  # path -> [sha-256, size]
    left_off: int  # files in the delivery folder that are not on the list

    def document(self) -> bytes:
        body = {"kind": "inventory", "version": 1, "number": self.number, "files": self.files}
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _digest(shelf: Shelf, path: str) -> str:
    data = shelf.read(path)
    if data is None:
        raise InventoryError("a file went away while the list was being made")
    return hashlib.sha256(data).hexdigest()


def _entry(shelf: Shelf, repository: str, path: str, size: int) -> Optional[list]:
    """The list's entry for one file, or None when it does not belong on the list."""
    name = PurePosixPath(path).name
    if not VAULT_PATH.fullmatch(path):
        return None
    if path.startswith(f"{repository}/") and RESTIC_NAME.fullmatch(name):
        return [name, size]
    if path == f"{repository}/config":
        return [_digest(shelf, path), size]
    if DIGEST_NAMED.fullmatch(path):
        digest = _digest(shelf, path)
        return [digest, size] if digest.startswith(path.rsplit("-", 1)[1][:12]) else None
    return None


def repository_paths(shelf: Shelf, repository: str) -> set:
    """The repository's own files as the list names them, without reading any: restic's files and its config, not
    its locks and not a half-written upload. ``erase`` compares these before and after it removes anything."""
    return {path for path in shelf.files()
            if path.startswith(f"{repository}/") and not path.startswith(f"{repository}/locks/")
            and VAULT_PATH.fullmatch(path)
            and (path == f"{repository}/config" or RESTIC_NAME.fullmatch(PurePosixPath(path).name))}


def build(shelf: Shelf, repository: str, number: int) -> Inventory:
    """List the delivery folder. ``repository`` is the repository's folder name inside it."""
    files, left_off = {}, 0
    for path, size in sorted(shelf.files().items()):
        ours = path.startswith(f"{repository}/") or DIGEST_NAMED.fullmatch(path)
        if not ours or path.startswith(f"{repository}/locks/"):
            continue
        entry = _entry(shelf, repository, path, size)
        if entry is None:
            left_off += 1
        else:
            files[path] = entry
    if f"{repository}/config" not in files:
        raise InventoryError("the repository's config is not in the delivery folder, so the list would hold no backup")
    return Inventory(number, files, left_off)


def next_number(previous: int) -> int:
    """The second the list is signed in, and always above the last one: the vault never takes an older number."""
    return max(int(time.time()), previous + 1)


def sign(document: bytes, number: int, key: Path, namespace: str = NAMESPACE, env: Optional[dict] = None) -> bytes:
    """``ssh-keygen -Y sign`` over the document, as the file name the vault expects. The key never leaves its file.
    ``env`` carries the owner key's askpass (lib/offsite_owner.py); the list key needs none."""
    with tempfile.TemporaryDirectory(prefix="grip-offsite-sign-") as folder:
        kind = "inventory" if namespace == NAMESPACE else "erase"
        file = Path(folder) / f"{kind}-{number}.json"
        file.write_bytes(document)
        done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", namespace, str(file)],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=300, env=env)
        signature = file.with_name(file.name + ".sig")
        if done.returncode or not signature.exists():
            raise InventoryError(f"ssh-keygen could not sign with {key} (exit {done.returncode})")
        return signature.read_bytes()


def verify(document: bytes, signature: bytes, public_key: str, principal: str, namespace: str) -> bool:
    """Whether ``signature`` is ``public_key``'s, over ``document``, in ``namespace``: ``ssh-keygen -Y verify``."""
    with tempfile.TemporaryDirectory(prefix="grip-offsite-verify-") as folder:
        signers, sig = Path(folder) / "signers", Path(folder) / "document.sig"
        signers.write_text(f'{principal} namespaces="{namespace}" {" ".join(public_key.split()[:2])}\n')
        sig.write_bytes(signature)
        done = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", principal, "-n", namespace,
                               "-s", str(sig)], input=document, capture_output=True, timeout=120)
    return done.returncode == 0


def deliver(shelf: Shelf, kind: str, number: int, document: bytes, signature: bytes) -> None:
    """The signature first, then the document: the vault reads a document only when both are whole."""
    shelf.put(f"signed/{kind}-{number}.json.sig", signature)
    shelf.put(f"signed/{kind}-{number}.json", document)


def prune_old_lists(shelf: Shelf, keep: int = KEEP) -> int:
    """Remove the older signed lists there, keeping the last ``keep``. Erase orders are never removed here."""
    numbers = sorted({int(m.group(1)) for m in map(LIST_NAME.fullmatch, shelf.files()) if m})
    old = numbers[:-keep] if keep else numbers
    shelf.remove([f"signed/inventory-{n}.json{ending}" for n in old for ending in ("", ".sig")])
    return len(old)


def publish(shelf: Shelf, repository: str, key: Path, previous: int) -> Inventory:
    """Make, sign and deliver one list, and keep the last ten. Call it only after restic check has passed."""
    if not key.exists():
        raise InventoryError(f"the signing key {key} is missing: make it with "
                             f"ssh-keygen -t ed25519 -N '' -C grip-offsite-list -f {key}")
    inventory = build(shelf, repository, next_number(previous))
    document = inventory.document()
    deliver(shelf, "inventory", inventory.number, document, sign(document, inventory.number, key))
    prune_old_lists(shelf)
    return inventory
