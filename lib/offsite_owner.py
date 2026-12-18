"""The owner's key of the off-machine backup: it alone signs erase orders, and it asks V>> every time it is used.

``bin/grip-offsite-backup owner-key`` (V>> runs it once, in his own terminal) makes an ed25519 key that is encrypted
with a random passphrase. The passphrase goes into the login keychain and nowhere else: service
``com.grip.offsite.owner``, made with ``-T ""`` so that no program may read it without asking him, and typed to
``security(1)`` on a pseudo-terminal, never on a command line (the same way as ``lib/tick_grant.py``). ``ssh-keygen``
gets it through ``SSH_ASKPASS``, which runs ``bin/grip-offsite-owner-askpass`` to read that keychain item. So every
signature needs his click in the keychain's dialog; the machine's own list key cannot sign an erase order.

The vault on the server checks these signatures under the namespace ``grip-vault-erase`` (``docs/offsite-vault.md``).
"""

from __future__ import annotations

import json
import os
import secrets
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from offsite_inventory import InventoryError, deliver, sign, verify  # noqa: E402
from offsite_restic import SSH_OPTIONS, Shelf  # noqa: E402

SERVICE = "com.grip.offsite.owner"
ACCOUNT = "grip-offsite-owner"
NAMESPACE = "grip-vault-erase"
#: ``erase`` signs what it is about to remove under this namespace before it removes anything. The signature is the
#: keychain's question to V>>: without his click, or without his key, nothing is removed here or in the repository.
INTENT_NAMESPACE = "grip-offsite-erase-intent"
PROMPT_LIMIT = 128  # characters the `security add-generic-password -w` prompt keeps (measured in lib/tick_grant.py)
ASKPASS = Path(__file__).resolve().parents[1] / "bin" / "grip-offsite-owner-askpass"


class OwnerError(RuntimeError):
    """The owner's key could not be made or used. The message says what to do."""


def askpass_env() -> dict:
    """What ssh-keygen needs to ask the keychain for the passphrase: never a terminal, always the askpass program."""
    program = os.environ.get("GRIP_OFFSITE_ASKPASS") or str(ASKPASS)  # a test points this at a throwaway program
    return {**os.environ, "SSH_ASKPASS": program, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": os.environ.get("DISPLAY", ":0")}


def store_in_keychain(secret: str, timeout_s: float = 120) -> None:
    """Type the secret to ``security add-generic-password -w`` on a pseudo-terminal, so it never reaches argv."""
    if len(secret) > PROMPT_LIMIT:
        raise OwnerError(f"the keychain prompt keeps {PROMPT_LIMIT} characters")
    import pty
    pid, fd = pty.fork()
    if pid == 0:  # the child: its argv carries no secret
        os.execvp("security", ["security", "add-generic-password", "-a", ACCOUNT, "-s", SERVICE, "-T", "", "-w"])
    answered = _answer_prompts(fd, secret, time.monotonic() + timeout_s)
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != 0 or answered != 2:
        raise OwnerError(f"the keychain did not take the passphrase (exit {os.waitstatus_to_exitcode(status)}); "
                         f"if an item {SERVICE} is already there, remove it in Keychain Access first")


def _answer_prompts(fd: int, secret: str, deadline: float) -> int:
    answered, seen = 0, b""
    try:
        while time.monotonic() < deadline and answered < 2:
            if not select.select([fd], [], [], 1)[0]:
                continue
            data = os.read(fd, 1024)
            if not data:
                break
            seen += data.lower()
            if (answered == 0 and b"password data for new item" in seen) or (answered == 1 and b"retype" in seen):
                os.write(fd, secret.encode("ascii") + b"\n")
                answered, seen = answered + 1, b""
    except OSError:
        pass
    finally:
        os.close(fd)
    return answered


def make_key(key: Path, store: Callable[[str], None] = store_in_keychain) -> str:
    """Make the owner's key once. Returns its public half, which the server's signers file needs as ``owner``."""
    if key.exists() or key.with_suffix(".pub").exists():
        raise OwnerError(f"{key} is already there; an owner key is made once")
    key.parent.mkdir(parents=True, exist_ok=True)
    store(secrets.token_urlsafe(32))  # 43 characters; never printed, never written anywhere else
    done = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "grip-offsite-owner", "-f", str(key)],
                          env=askpass_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    if done.returncode or not key.exists():
        raise OwnerError("ssh-keygen could not make the key: the keychain must answer twice (click Allow, never "
                         "Always Allow)")
    os.chmod(key, 0o600)
    if subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)], capture_output=True).returncode == 0:
        raise OwnerError(f"{key} opens without a passphrase, so it would not ask you: remove it and run owner-key again")
    return key.with_suffix(".pub").read_text().strip()


def sign_order(order: dict, key: Path) -> bytes:
    """Sign an erase order with the owner's key. The keychain asks V>> first."""
    if not key.exists():
        raise OwnerError(f"there is no owner key at {key}: run bin/grip-offsite-backup owner-key in your own terminal")
    document = json.dumps(order, sort_keys=True, separators=(",", ":")).encode()
    try:
        return sign(document, order["number"], key, NAMESPACE, env=askpass_env())
    except InventoryError as exc:
        raise OwnerError(f"the order was not signed: {exc}. Did the keychain dialog get an Allow?") from exc


def trusted_owner(signers: Optional[str], repository: str) -> Optional[str]:
    """The owner key the vault trusts, from its signers file (the settings' ``vault_signers``), or None when the
    settings name none. The file is on the server for an ``sftp:`` repository, and on this computer otherwise."""
    if not signers:
        return None
    shelf = Shelf.beside(repository)
    if shelf.host is None:
        text = Path(signers).read_text(encoding="utf-8")
    else:
        done = subprocess.run(["ssh", *shlex.split(SSH_OPTIONS), shelf.host, f"cat -- {shlex.quote(signers)}"],
                              capture_output=True, timeout=120)
        if done.returncode:
            raise OwnerError("the vault's signers file could not be read, so the owner key cannot be checked")
        text = done.stdout.decode("utf-8", "replace")
    for parts in (line.split() for line in text.splitlines()):
        kinds = [i for i, part in enumerate(parts) if part.startswith(("ssh-", "ecdsa-", "sk-"))]
        if parts and parts[0] == "owner" and kinds and kinds[0] + 1 < len(parts):
            return " ".join(parts[kinds[0]:kinds[0] + 2])
    raise OwnerError("the vault's signers file names no owner key yet")


def sign_intent(intent: dict, key: Path, trusted: Optional[str] = None) -> bytes:
    """Sign what an erase is about to remove. The keychain asks V>>; nothing may be removed unless this returns.

    Refused when there is no owner key, when it is not the key the vault trusts, when ssh-keygen does not sign (no
    click, a denial), or when the signature does not check out with the owner's public key."""
    public_file = key.with_suffix(".pub")
    if not key.exists() or not public_file.exists():
        raise OwnerError(f"there is no owner key at {key}: run bin/grip-offsite-backup owner-key in your own terminal")
    public = public_file.read_text(encoding="utf-8")
    if trusted is not None and trusted.split()[:2] != public.split()[:2]:
        raise OwnerError(f"{key} is not the owner key the vault trusts, so it cannot stand for you")
    document = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
    try:
        signature = sign(document, intent["number"], key, INTENT_NAMESPACE, env=askpass_env())
    except InventoryError as exc:
        raise OwnerError("the erase was not signed, so nothing was removed. Did the keychain dialog get an Allow?") from exc
    if not verify(document, signature, public, "owner", INTENT_NAMESPACE):
        raise OwnerError("the signature does not check out with the owner's public key, so nothing was removed")
    return signature


def erase_order(files: list[str], number: int, after: int) -> dict:
    """The vault's erase order (docs/offsite-vault.md): ``files`` go at once, once a list at least as new as ``after``
    is in force and holds none of them."""
    if not files:
        raise OwnerError("the order names no file")
    return {"kind": "erase", "version": 1, "number": number, "after": after, "files": sorted(files)}


def send_order(shelf: Shelf, order: dict, key: Path) -> None:
    signature = sign_order(order, key)
    document = json.dumps(order, sort_keys=True, separators=(",", ":")).encode()
    deliver(shelf, "erase", order["number"], document, signature)


def held_back(kept_lists: list[dict], current: dict) -> list[str]:
    """The files the vault may still hold that the newest list no longer names: what ``approve`` lets go at once.
    ``kept_lists`` are this computer's copies of earlier signed lists, ``current`` the newest one."""
    earlier = set().union(*(set(kept["files"]) for kept in kept_lists)) if kept_lists else set()
    return sorted(earlier - set(current["files"]))


def confirm(question: str, answer: str, given: Optional[str] = None) -> bool:
    """Ask V>> to type ``answer``. ``given`` stands in for the typed reply in a test."""
    if given is not None:
        return given == answer
    if not sys.stdin.isatty():
        return False
    return input(f"{question} Type {answer} to go on: ").strip() == answer
