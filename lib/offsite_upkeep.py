"""The off-machine backup's work on the repository as a whole, after a good run of a set.

It needs the repository to itself, so it runs only when this computer's lock file can be held alone, and otherwise
waits for a later run. In this order, because each step trusts the one before:

1. ``restic check``, with the next of ``read_back_parts`` parts of the stored data read back and decrypted.
2. Every snapshot this computer made, and has not let go, is still on the server (``state/offsite-backup/
   snapshots.json``). A deleted snapshot is not something ``check`` can see. A snapshot is named as leaving before
   this computer forgets or rewrites it, so one that a cut-off run removed is let go, never taken for damage.
3. Once a day, the clean-up of ``lib/offsite_expire.py``, then ``restic check`` again.
4. A new signed list for the vault (``lib/offsite_inventory.py``), whenever anything changed.
5. The vault's own status, when the settings name it: an alarm when its verdict is ALARM, its last run is over two
   hours old, or it has not taken this computer's newest list within six hours.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import offsite_expire as expire  # noqa: E402
import offsite_inventory as inventory  # noqa: E402
import offsite_settings as cfg  # noqa: E402
from offsite_restic import SSH_OPTIONS, Busy, Restic, Shelf, held  # noqa: E402
from offsite_state import (  # noqa: E402
    Damaged, changing_repository_record, read_json, repository_lock, repository_record, say, state_dir, wall, write_json,
)

CHECK_EVERY_S = 20 * 3600
VAULT_LATE_S = 2 * 3600
VAULT_BEHIND_S = 6 * 3600
KEEP_LIST_COPIES = 60


# ── The snapshots this computer made ──────────────────────────────────────


def _ledger() -> Path:
    return state_dir() / "snapshots.json"


def known_snapshots(restic: Restic) -> set:
    """The snapshots this computer made and has not let go. The first time, whatever the server holds."""
    data = read_json(_ledger())
    if "ids" not in data:
        data["ids"] = sorted(s["id"] for s in restic.snapshots())
        write_json(_ledger(), data)
    return set(data["ids"])


def remember(added: set = frozenset(), dropped: set = frozenset()) -> None:
    data = read_json(_ledger())
    if "ids" in data:
        data["ids"] = sorted((set(data["ids"]) | set(added)) - set(dropped))
        data["leaving"] = sorted(set(data.get("leaving", [])) - set(dropped))
        write_json(_ledger(), data)


def expect_gone(ids) -> None:
    """This computer is about to remove these snapshots on purpose. Written BEFORE the removal, so a run cut off half
    way, or a prune that fails after a forget, is never taken for damage. An ID stays here until it is gone."""
    data = read_json(_ledger())
    if "ids" in data and ids:
        data["leaving"] = sorted(set(data.get("leaving", [])) | set(ids))
        write_json(_ledger(), data)


def removed_on_purpose(snapshot: str) -> bool:
    """Whether this computer removed, or set out to remove, this snapshot of its own."""
    data = read_json(_ledger())
    return snapshot in data.get("leaving", []) or ("ids" in data and snapshot not in data["ids"])


def verify_snapshots(restic: Restic) -> None:
    on_server = {s["id"] for s in restic.snapshots()}
    gone = known_snapshots(restic) - on_server
    unexplained = gone - set(read_json(_ledger()).get("leaving", []))
    if unexplained:
        raise Damaged(f"{len(unexplained)} snapshots this computer made are gone from the server, and it did not "
                      "remove them")
    if gone:
        remember(dropped=gone)  # removed on purpose by a run that stopped before it could say so


# ── The steps ─────────────────────────────────────────────────────────────


def check(restic: Restic, record: dict, parts: int) -> None:
    """The structure, and the next part of the stored data read back and decrypted."""
    part = record.get("read_back_part", 0) % parts + 1
    rows = restic.lines(["check", "--no-lock", f"--read-data-subset={part}/{parts}"])
    errors = rows[-1].get("num_errors", 1) if rows else 1
    if errors:
        raise Damaged(f"restic check found {errors} errors in the repository")
    record.update(read_back_part=part, checked_at=wall())


def sets_now(settings: cfg.Settings) -> dict:
    """Each set's totals in its newest proved snapshot, from the sets' records."""
    found = {}
    for bset in settings.sets:
        good = read_json(state_dir() / f"{bset.name}.json").get("good") or {}
        if good.get("sources"):
            found[bset.name] = {"files": sum(c["files"] for c in good["sources"].values()),
                                "bytes": sum(c["bytes"] for c in good["sources"].values())}
    return found


def _repository_folder(settings: cfg.Settings) -> str:
    return settings.repository.rstrip("/").rpartition("/")[2]


def publish(settings: cfg.Settings, record: dict) -> Optional[inventory.Inventory]:
    """Sign and deliver a new list, and keep a copy here for `approve`."""
    if not settings.list_key.exists():
        say(f"no signing key at {settings.list_key}, so no list was signed and the vault cannot follow this backup")
        return None
    signed = inventory.publish(Shelf.beside(settings.repository), _repository_folder(settings), settings.list_key,
                               record.get("list_number", 0))
    record.update(list_number=signed.number, listed_at=wall(), listed_files=len(signed.files))
    copies = state_dir() / "lists"
    write_json(copies / f"inventory-{signed.number}.json", {"number": signed.number, "files": signed.files})
    for old in sorted(copies.glob("inventory-*.json"))[:-KEEP_LIST_COPIES]:
        old.unlink()
    say(f"signed list {signed.number}: {len(signed.files)} files" +
        (f"; {signed.left_off} files beside the repository are not on it" if signed.left_off else ""))
    return signed


def _publish_or_say(settings: cfg.Settings, record: dict) -> list[str]:
    """A new signed list, or the alarm that it could not be made: the vault then keeps to the last list it took."""
    try:
        publish(settings, record)
    except inventory.InventoryError as exc:
        return [f"the vault's signed list was not made: {exc}"]
    return []


def vault_alarms(settings: cfg.Settings, record: dict) -> list[str]:
    """Read the vault's status over ssh. Each line is an alarm."""
    if not settings.vault_status or not settings.repository.startswith("sftp:"):
        return []
    host = settings.repository.split(":")[1]
    done = subprocess.run(["ssh", *shlex.split(SSH_OPTIONS), host, f"cat -- {shlex.quote(settings.vault_status)}"],
                          capture_output=True, timeout=120)
    try:
        status = json.loads(done.stdout)
    except ValueError:
        return ["the vault's status could not be read"] if done.returncode == 0 else []
    record["vault"] = {k: status.get(k) for k in ("verdict", "finished_at", "list_number", "complete", "held")}
    return _judge_vault(status, record)


def _judge_vault(status: dict, record: dict) -> list[str]:
    alarms = [f"the vault says: {a}" for a in status.get("alarms") or []] if status.get("verdict") == "ALARM" else []
    if wall() - status.get("finished_at", 0) > VAULT_LATE_S:
        alarms.append("the vault has not finished a run for over two hours")
    behind = status.get("list_number", 0) < record.get("list_number", 0)
    if behind and wall() - record.get("listed_at", wall()) > VAULT_BEHIND_S:
        alarms.append("the vault has not taken this computer's newest signed list for over six hours")
    return alarms


def _clean_up(restic: Restic, settings: cfg.Settings, record: dict) -> expire.Outcome:
    now = sets_now(settings)
    if any(b.name not in now for b in settings.sets):
        return expire.Outcome()  # a set with no proved copy yet: nothing expires until each set has one
    outcome = expire.clean_up(restic, now, record, settings.keep_days, leaving=expect_gone,
                              host=settings.machine or None)
    if outcome.pruned:
        remember(dropped=set(outcome.forgotten))
        check(restic, record, settings.read_back_parts)
    return outcome


def run(settings: cfg.Settings, changed: bool) -> list[str]:
    """Everything above, when it is due and the repository is free. Returns the alarms. Damaged is raised."""
    last = read_json(repository_record())
    due = changed or last.get("clean_up_due") or wall() - last.get("checked_at", 0) >= CHECK_EVERY_S
    if not due:
        return []
    try:
        with held(repository_lock()) as fd, changing_repository_record() as record:
            restic = Restic(settings.repository, settings.password_file, fd)
            check(restic, record, settings.read_back_parts)
            verify_snapshots(restic)
            outcome = _clean_up(restic, settings, record)
            alarms = _publish_or_say(settings, record) + vault_alarms(settings, record)
    except Busy:
        return []
    if expire.describe(outcome) and not outcome.held:
        say(expire.describe(outcome))
    return [f"CLEAN-UP WAITS: {line}" for line in outcome.held] + alarms
