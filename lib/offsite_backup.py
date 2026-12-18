"""Encrypted off-machine backup: named sets of folders, copied with restic, proved, and brought back.

Commands (``bin/grip-offsite-backup <command>``):

    push [SET ...] [--scheduled]          copy each set and prove the copy; --scheduled does only what is due
    status [--json]                       when each set was last proved, and whether that is too long ago
    list [SET]                            the copies of a set: when, how many files, how big
    restore SET --to DIR [--snapshot ID]  put a copy into a new or empty folder
    accept SET                            after a "smaller" alarm: the smaller folder is the new normal
    install | uninstall                   the launchd jobs, one for each set (macOS)
    owner-key                             V>> only, once: the key that signs erase orders, kept in the keychain
    approve                               V>> only: let the vault remove at once what left the backup
    erase PATH ... | erase --finish       V>> only: erase files from the folders, every snapshot and the vault

restic (``lib/offsite_restic.py``) encrypts on this computer, sends only what is new, goes on after a cut and keeps
every copy apart from the next. This module decides what to copy and when, and proves each copy: it lists the snapshot
from the repository, counts each folder in it, restores random files into a private scratch folder and compares them
with the originals. A copy counts only once that proof holds.

Exit codes, the worst set first: 4 a copy is damaged or gone from the server, 3 a folder shrank by more than a tenth
(the snapshot is safely taken first), 2 the settings or the programs are missing, 1 the last proved copy is too old,
0 everything else. A short time offline is not an alarm: see :func:`overdue`.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import random
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import offsite_settings as cfg  # noqa: E402
import offsite_state as st  # noqa: E402
import offsite_upkeep as upkeep  # noqa: E402
from offsite_expire import NEWEST_SHARE  # noqa: E402
from offsite_restic import (  # noqa: E402
    COMPLETE, NO_REPOSITORY, SOME_UNREADABLE, Busy, Entry, Restic, ResticError, Shelf, clear_dead_locks, held,
    missing_program, moment,
)
from offsite_inventory import InventoryError  # noqa: E402
from offsite_state import Damaged, pattern_line, read_json, say, splits_a_pattern_line, state_dir, write_json  # noqa: E402

EXIT_OK, EXIT_FAILING, EXIT_SETTINGS, EXIT_SMALLER, EXIT_DAMAGED = 0, 1, 2, 3, 4
AWAKE_BEFORE_ALARM_H = 3  # an old copy is an alarm only once the computer was awake this long without a new one
SHRINK = NEWEST_SHARE  # fewer files or bytes than this share of the last good run is an alarm
PROOF_FILES = 10
RESTORE_WAIT_S = 600  # a restore waits this long for a clean-up or an erase on this computer
PROOF_FILE_MAX = 64 * 2**20
PROOF_TOTAL_MAX = 256 * 2**20
#: Beside the repository a name carries the start of its file's digest, because a path there never changes content.
RECOVERY_KEY = (re.compile(r"recovery-key-[0-9a-f]{12}\.age"), "recovery-key-{}.age")
PICK = random.SystemRandom()


# ── What this computer knows about one set ────────────────────────────────


class Record:
    """``state/offsite-backup/<set>.json``: the last good copy, any trouble since, and awake time since the proof."""

    def __init__(self, name: str) -> None:
        self.path = state_dir() / f"{name}.json"
        self.data = read_json(self.path)

    @property
    def good(self) -> dict:
        return self.data.get("good") or {}

    def save(self) -> None:
        write_json(self.path, self.data)

    def proved(self, **facts) -> None:
        self.data.update(good={"at": st.wall(), **facts}, awake_s=0.0, awake_mark=st.awake())
        self.data.pop("trouble", None)
        self.data.pop("smaller", None)
        self.save()

    def trouble(self, kind: str, message: str) -> None:
        self.data["trouble"] = {"kind": kind, "message": message, "at": st.wall()}
        self.save()


def awake_s(record: Record) -> float:
    """Awake time since the last proof. It is added up at every run, so it counts over sleeps and restarts."""
    now, mark = st.awake(), record.data.get("awake_mark")
    gained = 0.0 if mark is None else (now - mark if now >= mark else now)  # after a restart the clock is at zero
    return record.data.get("awake_s", 0.0) + gained


def count_awake(record: Record) -> None:
    record.data.update(awake_s=awake_s(record), awake_mark=st.awake())
    record.data.setdefault("first_try_at", st.wall())
    record.save()


def age_h(record: Record) -> float:
    """Hours since the last proof by the calendar, which counts sleep and time switched off."""
    since = record.good.get("at") or record.data.get("first_try_at") or st.wall()
    return (st.wall() - since) / 3600


def overdue(record: Record, limit_h: float) -> bool:
    """Too old by the calendar AND awake long enough since to have done better: a Mac that was off is no alarm."""
    return age_h(record) >= limit_h and awake_s(record) >= AWAKE_BEFORE_ALARM_H * 3600


# ── The repository and its key ────────────────────────────────────────────


def open_repository(settings: cfg.Settings, *, create: bool) -> None:
    """The key file, the key for another computer, then the repository: in that order, so no copy can exist whose key is
    only on this computer. On a new computer the key file comes back from the server, opened with your SSH key."""
    with held(st.repository_lock(), wait_s=600) as fd, st.changing_repository_record() as record:
        restic = Restic(settings.repository, settings.password_file, fd)
        shelf = Shelf.beside(settings.repository)
        made = _key_file(settings, shelf, create)
        if create:
            _recovery_key(settings, shelf, record)
        made = _repository(restic, record, create) or made
    if made:
        print(recovery_steps(settings))


def _named(shelf: Shelf, kind: tuple) -> list[str]:
    """The files of one kind beside the repository."""
    return sorted(name for name in shelf.files() if kind[0].fullmatch(name))


def _key_file(settings: cfg.Settings, shelf: Shelf, create: bool) -> bool:
    """Make sure the repository's key is in its file here. True when a new key was made."""
    if settings.password_file.exists():
        return False
    for name in _named(shelf, RECOVERY_KEY):
        try:
            _private_file(settings.password_file, _open_with_ssh_key(shelf.read(name) or b"", settings.identity_file))
        except Damaged:
            continue
        say(f"the repository's key was fetched from beside it and opened with {settings.identity_file}")
        return False
    if not create or _named(shelf, RECOVERY_KEY):
        raise cfg.SettingsError(f"there is no key file at {settings.password_file}, and no recovery key beside the "
                                f"repository opens with {settings.identity_file}")
    _private_file(settings.password_file, secrets.token_urlsafe(32).encode() + b"\n")
    return True


def _private_file(file: Path, data: bytes) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_name(file.name + ".new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(temporary, file)


def _open_with_ssh_key(blob: bytes, identity: Path) -> bytes:
    done = subprocess.run(["age", "-d", "-i", str(identity)], input=blob, capture_output=True, timeout=120)
    if done.returncode:
        raise Damaged(f"the recovery key does not open with {identity}")
    return done.stdout


def _opens_to(blob: bytes, identity: Path, key: bytes) -> bool:
    try:
        return hashlib.sha256(_open_with_ssh_key(blob, identity)).digest() == hashlib.sha256(key).digest()
    except (Damaged, subprocess.TimeoutExpired):
        return False


def _put_named(shelf: Shelf, kind: tuple, data: bytes) -> str:
    """Put ``data`` beside the repository under a name that holds its digest, and remove the older versions."""
    old = _named(shelf, kind)
    name = kind[1].format(hashlib.sha256(data).hexdigest()[:12])
    shelf.put(name, data)
    shelf.remove([n for n in old if n != name])
    return name


def _recovery_key(settings: cfg.Settings, shelf: Shelf, record: dict) -> None:
    """Keep the key, encrypted to every recipient, beside the repository, and prove that it opens. Daily is enough."""
    wanted = hashlib.sha256("\n".join(sorted(settings.recipients)).encode()).hexdigest()
    if record.get("recipients") == wanted and st.wall() - record.get("recovery_proved_at", 0) < 20 * 3600:
        return
    key = settings.password_file.read_bytes()
    current = record.get("recovery_key") if record.get("recipients") == wanted else None
    if not current or not _opens_to(shelf.read(current) or b"", settings.identity_file, key):
        flags = list(itertools.chain.from_iterable(("-r", r) for r in settings.recipients))
        done = subprocess.run(["age", *flags], input=key, capture_output=True, timeout=120)
        if done.returncode:
            raise cfg.SettingsError("age could not encrypt to the recipients: check that each is a public key")
        current = _put_named(shelf, RECOVERY_KEY, done.stdout)
        say(f"{current} written beside the repository, for {len(settings.recipients)} keys")
    if not _opens_to(shelf.read(current) or b"", settings.identity_file, key):
        raise Damaged(f"{current} beside the repository does not open to this computer's key")
    record.update(recipients=wanted, recovery_key=current, recovery_proved_at=st.wall())
    steps = state_dir() / "HOW-TO-RECOVER.txt"  # here, not on the server: the vault keeps only the backup's own files
    _private_file(steps, recovery_steps(settings, current).encode())


def _config(restic: Restic) -> dict:
    return json.loads("\n".join(restic.lines(["cat", "config", "--no-lock"], as_json=False)))


def _repository(restic: Restic, record: dict, create: bool) -> bool:
    """Open the repository, or make it the first time. True when it was made now."""
    try:
        config = _config(restic)
    except ResticError as exc:
        if exc.code != NO_REPOSITORY:
            raise
        if record.get("id"):
            raise Damaged("the repository is gone from the server, and this computer made copies there") from exc
        if not create:
            raise cfg.SettingsError(f"there is no repository at {restic.repository}") from exc
        restic.lines(["init", "--repository-version", "2"], as_json=False)
        record["id"] = _config(restic)["id"]
        return True
    if record.setdefault("id", config["id"]) != config["id"]:
        raise Damaged("another repository is in the place of the one this computer made copies in")
    return False


# ── Copy and prove one set ────────────────────────────────────────────────


def _walk(top: Path) -> Iterator[Path]:
    yield top
    if top.is_dir() and not top.is_symlink():
        yield from sorted(top.rglob("*"))


def fingerprint(bset: cfg.BackupSet) -> str:
    """What any change touches (type, size, times) of every entry, so an unchanged set is not copied again."""
    digest = hashlib.sha256()
    for path in itertools.chain.from_iterable(_walk(s.path) for s in bset.present()):
        info = path.lstat()
        digest.update(f"{path}\0{info.st_mode}\0{info.st_size}\0{info.st_mtime_ns}\0{info.st_ctime_ns}\n".encode())
    return digest.hexdigest()


def _progress(bset: cfg.BackupSet):
    """Write what a long run is doing to state/offsite-backup/<set>.progress, every ten seconds at most."""
    shown = [0.0]

    def write(row: dict) -> None:
        if time.monotonic() - shown[0] < 10:
            return
        shown[0] = time.monotonic()
        left = row.get("seconds_remaining")
        text = (f"{bset.name}: {row.get('percent_done', 0):.0%}, {row.get('bytes_done', 0) / 2**30:.2f} of "
                f"{row.get('total_bytes', 0) / 2**30:.2f} GiB gone through, {row.get('files_done', 0)} of "
                f"{row.get('total_files', 0)} files" + (f", about {left // 60} min left" if left else ""))
        (state_dir() / f"{bset.name}.progress").write_text(time.strftime("%Y-%m-%d %H:%M:%SZ ", time.gmtime()) + text)
    return write


def copy(restic: Restic, settings: cfg.Settings, bset: cfg.BackupSet) -> str:
    """One snapshot of the set. restic is tried a second time when files changed while it read them."""
    args = ["backup", "--host", settings.machine, "--tag", bset.name, "--group-by", "host,tags"]
    args += ["--limit-upload", str(bset.upload_limit_kib)] if bset.upload_limit_kib else []
    targets = ["--", *[s.argument for s in bset.present()]]
    report = restic.run([*args, *targets], cwd=cfg.home(), on_status=_progress(bset))
    if report.code == SOME_UNREADABLE:
        report = restic.run([*args, *targets], cwd=cfg.home(), on_status=_progress(bset))
    if report.code == COMPLETE and report.totals.get("snapshot_id"):
        return report.totals["snapshot_id"]
    unreadable = f"{report.unreadable} files could not be read" if report.code == SOME_UNREADABLE else ""
    raise ResticError("backup", report.code, unreadable or report.message)


@dataclass(frozen=True)
class Proof:
    snapshot: str
    sources: dict  # each source as stored -> {"files": n, "bytes": n}
    restored: int


def prove(restic: Restic, snapshot: str, bset: cfg.BackupSet) -> Proof:
    """Count each folder in the snapshot, then restore random files and compare them with the originals. A set whose
    files are all too large to restore beside the originals has one of them streamed back and compared instead."""
    entries = restic.entries(snapshot)
    counts = {s.stored: {"files": 0, "bytes": 0} for s in bset.sources}
    for stored_path, entry in entries.items():
        source = bset.source_of(stored_path)
        if source and entry.kind == "file":
            counts[source.stored]["files"] += 1
            counts[source.stored]["bytes"] += entry.size
    files = {p: e for p, e in entries.items() if e.kind == "file" and bset.source_of(p) and not splits_a_pattern_line(p)}
    if not files:
        return Proof(snapshot, counts, 0)
    if all(e.size > PROOF_FILE_MAX for e in files.values()):
        return Proof(snapshot, counts, _stream_and_compare(restic, snapshot, bset, files))
    chosen = _choose(files, bset)
    if not chosen:
        raise ResticError("restore", 1, "every file changed after it was copied, so none could be compared")
    return Proof(snapshot, counts, _restore_and_compare(restic, snapshot, bset, chosen))


def _local(bset: cfg.BackupSet, stored_path: str) -> Path:
    """Where a path of the snapshot is on this computer. A source outside the home folder is kept under its full path,
    one inside it under its path from the home folder, so the source that holds the path says which."""
    source = bset.source_of(stored_path)
    if source is None:
        raise ValueError("a path of the snapshot that belongs to no source of the set")
    rest = stored_path[len(source.stored):].lstrip("/")
    return source.path / rest if rest else source.path


def _same_as_here(bset: cfg.BackupSet, stored_path: str, entry: Entry) -> bool:
    try:
        info = _local(bset, stored_path).lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == entry.size and abs(info.st_mtime_ns // 1000 - entry.micros) <= 1


def _choose(files: dict, bset: cfg.BackupSet) -> list[str]:
    """Random files that are still the same here and small enough to restore beside the originals."""
    small = [p for p, e in files.items() if e.size <= PROOF_FILE_MAX]
    chosen, total = [], 0
    for path in PICK.sample(small, min(len(small), PROOF_FILES * 4)):
        fits = len(chosen) < PROOF_FILES and total + files[path].size <= PROOF_TOTAL_MAX
        if fits and _same_as_here(bset, path, files[path]):
            chosen.append(path)
            total += files[path].size
    return chosen


def _sha256(file: Path) -> str:
    with open(file, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _restore_and_compare(restic: Restic, snapshot: str, bset: cfg.BackupSet, chosen: list[str]) -> int:
    """Restore the chosen files into a private scratch folder and compare each with its original. Returns how many
    were compared. A file that is missing from the restore, or differs, is damage; one that changed here meanwhile is
    left out of the count, and when that leaves none, nothing was proved."""
    with tempfile.TemporaryDirectory(prefix="restore-check-", dir=state_dir()) as scratch:
        wanted = Path(scratch) / "wanted.txt"
        wanted.write_text("".join(pattern_line(p) + "\n" for p in chosen), encoding="utf-8")
        report = restic.run(["restore", "--no-lock", snapshot, "--target", f"{scratch}/out", "--include-file", str(wanted)])
        if report.code != COMPLETE:
            raise ResticError("restore", report.code, report.message)
        verdicts = [_compare(Path(f"{scratch}/out{p}"), _local(bset, p)) for p in chosen]
    if verdicts.count("different"):
        raise Damaged(f"{verdicts.count('different')} of {len(chosen)} files restored from the copy are not the same "
                      "as here")
    if not verdicts.count("same"):
        raise ResticError("restore", 1, "every chosen file changed while it was compared, so none was proved")
    return verdicts.count("same")


def _compare(restored: Path, here: Path) -> str:
    """"same", "different", or "changed" when the original changed while it was compared, which proves nothing."""
    if not restored.is_file():
        return "different"
    before = here.stat()
    same = restored.stat().st_size == before.st_size and _sha256(restored) == _sha256(here)
    if same:
        return "same"
    return "changed" if here.stat().st_mtime_ns != before.st_mtime_ns else "different"


def _stream_and_compare(restic: Restic, snapshot: str, bset: cfg.BackupSet, files: dict) -> int:
    """For a set of large files only: stream one that is unchanged here back from the copy and compare checksums."""
    unchanged = [p for p in PICK.sample(list(files), min(len(files), PROOF_FILES)) if _same_as_here(bset, p, files[p])]
    if not unchanged:
        raise ResticError("dump", 1, "every file changed after it was copied, so none could be compared")
    path = unchanged[0]
    got = restic.digest(["dump", "--no-lock", snapshot, path])  # with the lock and the stall watchdog of every run
    if got != _sha256(_local(bset, path)) and _same_as_here(bset, path, files[path]):
        raise Damaged("a large file streamed back from the copy is not the same as here")
    return 1


# ── One run for one set ───────────────────────────────────────────────────


def _shrank(before: dict, now: dict) -> bool:
    return now["files"] < SHRINK * before.get("files", 0) or now["bytes"] < SHRINK * before.get("bytes", 0)


def _smaller(bset: cfg.BackupSet, before: dict, proof: Proof) -> list[str]:
    """The sources that shrank by more than a tenth since the last good run. An optional one may go away."""
    gone_allowed = {s.stored for s in bset.sources if s.optional and not s.path.exists()}
    return [f"{stored}: {before[stored].get('files', 0)} files, {before[stored].get('bytes', 0)} bytes before; "
            f"{now['files']} files, {now['bytes']} bytes now"
            for stored, now in proof.sources.items()
            if stored in before and stored not in gone_allowed and _shrank(before[stored], now)]


class SetRun:
    """Copy and prove one set, and say what happened in one line."""

    def __init__(self, settings: cfg.Settings, bset: cfg.BackupSet) -> None:
        self.settings, self.bset, self.record = settings, bset, Record(bset.name)
        self.made = False  # a new snapshot was made

    def due(self) -> bool:
        return not self.record.good or age_h(self.record) >= self.bset.schedule.due_after_h

    def run(self) -> int:
        count_awake(self.record)
        try:
            open_repository(self.settings, create=True)
            with held(st.repository_lock(), shared=True, wait_s=600) as fd:
                proof = self._copy_and_prove(Restic(self.settings.repository, self.settings.password_file, fd))
        except Damaged as exc:
            self.record.trouble("damaged", str(exc))
            say(f"BACKUP DAMAGED: {self.bset.name}: {exc}")
            return EXIT_DAMAGED
        except (ResticError, Busy, OSError, subprocess.SubprocessError) as exc:
            return self._failed(str(exc))
        return self._judge(proof)

    def _copy_and_prove(self, restic: Restic) -> Proof:
        if self.bset.missing():
            say(f"{self.bset.name}: {len(self.bset.missing())} of its folders are not there; the others are copied")
        digest = fingerprint(self.bset)
        known = {s["id"] for s in restic.snapshots(self.bset.name)}
        for earlier in (self.record.good, self.record.data.get("smaller") or {}):
            if earlier.get("digest") == digest and earlier.get("snapshot") in known:
                return prove(restic, earlier["snapshot"], self.bset)
        last = self.record.good.get("snapshot")
        if last and last not in known and not upkeep.removed_on_purpose(last):
            raise Damaged(f"the last proved copy ({last[:8]}) is gone from the server")
        self.record.data["last_digest"] = digest
        snapshot = copy(restic, self.settings, self.bset)
        upkeep.remember(added={snapshot})
        self.made = True
        return prove(restic, snapshot, self.bset)

    def _judge(self, proof: Proof) -> int:
        digest = self.record.data.pop("last_digest", None) or self.record.good.get("digest")
        lines = _smaller(self.bset, self.record.good.get("sources") or {}, proof)
        lines += [f"{s.stored}: not there at all" for s in self.bset.missing()]
        if lines:
            self.record.data["smaller"] = {"snapshot": proof.snapshot, "digest": digest, "sources": proof.sources}
            self.record.trouble("smaller", "; ".join(lines))
            say(f"BACKUP SMALLER: {self.bset.name}: snapshot {proof.snapshot[:8]} is safely taken, but "
                f"{'; '.join(lines)}. If that is meant, run: bin/grip-offsite-backup accept {self.bset.name}")
            return EXIT_SMALLER
        self.record.proved(snapshot=proof.snapshot, digest=digest, sources=proof.sources, restored=proof.restored)
        files = sum(c["files"] for c in proof.sources.values())
        say(f"{self.bset.name}: snapshot {proof.snapshot[:8]} holds {files} files; {proof.restored} random files "
            "were restored from it and are the same as here")
        return EXIT_OK

    def _failed(self, message: str) -> int:
        self.record.trouble("failed", message)
        hours = age_h(self.record)
        have = f"the last proved copy is {hours:.0f} h old" if self.record.good else f"no copy is proved yet ({hours:.0f} h)"
        if overdue(self.record, self.bset.schedule.alarm_after_h):
            say(f"BACKUP FAILING: {self.bset.name}: {message} ({have})")
            return EXIT_FAILING
        say(f"{self.bset.name}: {message} ({have}, so this is not an alarm yet)")
        return EXIT_OK


def push(names: list[str], scheduled: bool = False) -> int:
    try:
        settings = cfg.load(to_copy=True)
        chosen = [settings.named(n) for n in names] or list(settings.sets)
    except cfg.SettingsError as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    problem = missing_program()
    if problem:
        say(f"grip-offsite-backup: {problem}")
        return EXIT_SETTINGS
    runs = [SetRun(settings, bset) for bset in chosen]
    code = max(_push_one(settings, one, scheduled) for one in runs)
    if code in (EXIT_DAMAGED, EXIT_SETTINGS) or not any(one.record.good for one in runs):
        return code
    return max(code, _upkeep(settings, changed=any(one.made for one in runs)))


def _push_one(settings: cfg.Settings, one: SetRun, scheduled: bool) -> int:
    if scheduled and not one.due():
        return EXIT_OK
    try:
        with held(state_dir() / f"{one.bset.name}.lock"):
            _clear_dead_locks(settings)
            return one.run()
    except Busy:
        if overdue(one.record, one.bset.schedule.alarm_after_h):  # a run that hangs must not look like a good day
            say(f"BACKUP FAILING: {one.bset.name}: another run has held this set while its last proved copy grew too "
                f"old ({age_h(one.record):.0f} h): look for a run that hangs")
            return EXIT_FAILING
        say(f"{one.bset.name}: another run of this set is still going")
        return EXIT_OK


def _upkeep(settings: cfg.Settings, changed: bool) -> int:
    """Check the repository, keep 23 days, sign the vault's list and read its status (lib/offsite_upkeep.py)."""
    try:
        alarms = upkeep.run(settings, changed)
    except Damaged as exc:
        say(f"BACKUP DAMAGED: {exc}")
        return EXIT_DAMAGED
    except (ResticError, OSError, subprocess.SubprocessError, ValueError) as exc:
        say(f"the check of the whole repository did not finish ({exc}); the next run tries again")
        return EXIT_OK
    for line in alarms:
        say(f"BACKUP ALARM: {line}")
    if any(line.startswith("CLEAN-UP WAITS") for line in alarms):
        return EXIT_SMALLER
    return EXIT_FAILING if alarms else EXIT_OK


def _clear_dead_locks(settings: cfg.Settings) -> None:
    """While no run of this computer uses the repository, a lock of this computer belongs to a run that is gone."""
    try:
        with held(st.repository_lock()) as fd:
            for stale in state_dir().glob("restore-check-*"):  # left by a proof that was cut off
                shutil.rmtree(stale, ignore_errors=True)
            if settings.password_file.exists():
                gone = clear_dead_locks(Restic(settings.repository, settings.password_file, fd))
                if gone:
                    say(f"removed {gone} locks that runs which were cut off had left in the repository")
    except (Busy, ResticError):
        pass


# ── The steps for another computer ────────────────────────────────────────


def _full_host(host: str) -> str:
    """``user@host`` as another computer must type it: an alias in this computer's ~/.ssh/config means nothing there."""
    done = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, timeout=30)
    values = dict(line.split(" ", 1) for line in done.stdout.splitlines() if " " in line)
    if done.returncode or "hostname" not in values:
        return host
    user = f"{values['user']}@" if values.get("user") else ""
    return user + values["hostname"]


def recovery_steps(settings: cfg.Settings, key_name: Optional[str] = None) -> str:
    """Exact steps, with this computer's real values, to get the files back on another computer."""
    shelf = Shelf.beside(settings.repository)
    key_name = key_name or read_json(st.repository_record()).get("recovery_key") or "recovery-key-*.age"
    if shelf.host:
        host = _full_host(shelf.host)
        fetch = f"ssh {host} 'cat {shelf.folder}/{key_name}'"
        repository = f"sftp:{host}:{settings.repository.split(':', 2)[2]}"
    else:
        fetch, repository = f"cat {shelf.folder}/{key_name}", settings.repository
    names = [s.name for s in settings.sets] or ["SET"]
    return RECOVERY_TEMPLATE.format(n=len(settings.recipients), fetch=fetch, repository=repository,
                                    first=names[0], sets=", ".join(names))


RECOVERY_TEMPLATE = """
HOW TO GET THESE FILES BACK ON ANOTHER COMPUTER. Keep this somewhere that is not this computer.

The copies are encrypted on this computer, and the server holds no key that opens them. Any ONE of the {n} SSH keys
named as recipients opens them. On the other computer, which must reach the server, type:

1. brew install restic age        (on Linux: your package manager)
2. umask 077
   {fetch} | age -d -i ~/.ssh/YOUR-PRIVATE-KEY > ~/restic-key
3. export RESTIC_REPOSITORY='{repository}'
   export RESTIC_PASSWORD_FILE=~/restic-key
4. restic snapshots               (every copy and its time; the sets are: {sets})
5. restic restore latest --tag {first} --target ~/recovered
   The files go under ~/recovered, laid out as in the home folder. If it stops, type the same line again: it goes on.
   Another set: its name after --tag. An older copy: its ID from step 4 in the place of the word latest.
6. rm ~/restic-key
"""


# ── status, list, accept, restore ─────────────────────────────────────────


def status(as_json: bool = False) -> int:
    try:
        settings = cfg.load(to_copy=True)
    except cfg.SettingsError as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    rows = [_status_row(bset) for bset in settings.sets]
    print(json.dumps(rows, indent=1) if as_json else "\n".join(row["line"] for row in rows))
    return max(row["exit"] for row in rows)


def _status_row(bset: cfg.BackupSet) -> dict:
    record = Record(bset.name)
    good, trouble = record.good, record.data.get("trouble") or {}
    exit_code = {"damaged": EXIT_DAMAGED, "smaller": EXIT_SMALLER}.get(trouble.get("kind"), EXIT_OK)
    if exit_code == EXIT_OK and overdue(record, bset.schedule.alarm_after_h):
        exit_code = EXIT_FAILING
    files = sum(c.get("files", 0) for c in (good.get("sources") or {}).values())
    line = (f"{bset.name}: proved {age_h(record):.1f} h ago, {files} files, snapshot {(good.get('snapshot') or '-')[:8]}"
            if good else f"{bset.name}: no copy is proved yet")
    if trouble:
        line += f"; last problem ({trouble['kind']}): {trouble['message']}"
    alarms = {EXIT_FAILING: " -- ALARM: too old", EXIT_SMALLER: " -- ALARM: smaller", EXIT_DAMAGED: " -- ALARM: damaged"}
    return {"set": bset.name, "proved_at": good.get("at"), "snapshot": good.get("snapshot"), "files": files,
            "awake_hours_since": round(awake_s(record) / 3600, 2), "trouble": trouble or None, "exit": exit_code,
            "line": line + alarms.get(exit_code, "")}


def accept(name: str) -> int:
    """After a "smaller" alarm: the smaller set is the new normal. Nothing is deleted anywhere."""
    try:
        bset = cfg.load(to_copy=True).named(name)
    except cfg.SettingsError as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    record = Record(bset.name)
    smaller = record.data.get("smaller")
    if not smaller and record.good.get("sources") and read_json(st.repository_record()).get("clean_up_held"):
        _accept_clean_up(name, record.good)
        say(f"{name}: the clean-up may go on from its newest proved copy")
        return EXIT_OK
    if not smaller:
        say(f"{name}: there is no smaller copy waiting to be accepted")
        return EXIT_OK
    record.proved(**smaller, restored=0)
    _accept_clean_up(name, smaller)
    say(f"{name}: snapshot {smaller['snapshot'][:8]} is now the normal size; the older copies are kept as they are")
    return EXIT_OK


def _accept_clean_up(name: str, good: dict) -> None:
    import offsite_expire
    totals = {"files": sum(c["files"] for c in good["sources"].values()),
              "bytes": sum(c["bytes"] for c in good["sources"].values())}
    with st.changing_repository_record() as repository:
        offsite_expire.accept(repository, name, totals, good["snapshot"])


def _size(snapshot: dict) -> int:
    return (snapshot.get("summary") or {}).get("total_files_processed", 0)


def list_copies(name: Optional[str]) -> int:
    try:
        settings = cfg.load(to_copy=False)
        open_repository(settings, create=False)
        snapshots = Restic(settings.repository, settings.password_file).snapshots(name)
    except Damaged as exc:
        say(f"BACKUP DAMAGED: {exc}")
        return EXIT_DAMAGED
    except (cfg.SettingsError, ResticError) as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    for snapshot in snapshots:
        size = (snapshot.get("summary") or {}).get("total_bytes_processed", 0)
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(moment(snapshot["time"])))
        print(f"{snapshot['short_id']}  {when}  {','.join(snapshot.get('tags') or [])}  {_size(snapshot)} files  {size} bytes")
    return EXIT_OK


def choose_snapshot(snapshots: list[dict], wanted: Optional[str]) -> dict:
    """The one asked for, or the newest. The newest is refused when it is much smaller than a recent one."""
    if wanted:
        found = [s for s in snapshots if s["id"].startswith(wanted)]
        if len(found) != 1:
            raise cfg.SettingsError(f"{len(found)} copies match {wanted!r}; run list, and give more of the ID")
        return found[0]
    if not snapshots:
        raise cfg.SettingsError("there is no copy of this set")
    newest, biggest = snapshots[-1], max(snapshots[-30:], key=_size)
    if _size(newest) < SHRINK * _size(biggest):
        raise cfg.SettingsError(f"the newest copy ({newest['short_id']}) holds {_size(newest)} files and an earlier one "
                                f"({biggest['short_id']}) {_size(biggest)}. Run list, then choose with --snapshot ID")
    return newest


def restore(name: str, to_dir: Path, wanted: Optional[str] = None) -> int:
    """Put a copy into a folder that is new or empty. A restore that stopped goes on when it is run again the same way.
    It holds this computer's lock and restic's own, so no clean-up or erase, here or elsewhere, removes data from
    under it."""
    try:
        settings = cfg.load(to_copy=False)
        open_repository(settings, create=False)
        with held(st.repository_lock(), shared=True, wait_s=RESTORE_WAIT_S) as fd:
            restic = Restic(settings.repository, settings.password_file, fd)
            snapshot = choose_snapshot(restic.snapshots(name), wanted)
            marker = to_dir / f".restoring-{snapshot['id'][:12]}"
            _check_target(to_dir, marker)
            marker.touch()
            report = restic.run(["restore", snapshot["id"], "--target", str(to_dir), "--verify"])
    except Damaged as exc:
        say(f"BACKUP DAMAGED: {exc}")
        return EXIT_DAMAGED
    except Busy:
        say("a clean-up or an erase on this computer is using the copies: run the restore again when it ends")
        return EXIT_FAILING
    except (cfg.SettingsError, ResticError, OSError) as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    if report.code != COMPLETE:
        say(f"the restore stopped (restic exit {report.code}). Run the same command again: it goes on from there")
        return EXIT_FAILING
    marker.unlink()
    say(f"restored copy {snapshot['short_id']} of {name} into {to_dir}, and checked every file against the copy")
    return EXIT_OK


def _check_target(to_dir: Path, marker: Path) -> None:
    if to_dir.exists() and not to_dir.is_dir():
        raise cfg.SettingsError(f"{to_dir} is not a folder")
    to_dir.mkdir(parents=True, exist_ok=True)
    if any(to_dir.iterdir()) and not marker.exists():
        raise cfg.SettingsError(f"{to_dir} is not empty. A restore goes only into a new or empty folder, or goes on in "
                                "one that it began")


# ── The owner's commands: owner-key, approve, erase ───────────────────────


def owner_key() -> int:
    """Make the owner's key once, in V>>'s own terminal, and print its public half for the server's signers file."""
    import offsite_owner
    try:
        public = offsite_owner.make_key(cfg.load(to_copy=False).owner_key)
    except (cfg.SettingsError, offsite_owner.OwnerError) as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    print("The owner key is made. Add this line to the server's signers file as the owner:")
    print(f'owner namespaces="grip-vault-erase" {public}')
    return EXIT_OK


def _list_copies() -> list[dict]:
    return [read_json(f) for f in sorted((state_dir() / "lists").glob("inventory-*.json"))]


def _next_order(record: dict) -> int:
    import offsite_inventory
    number = offsite_inventory.next_number(record.get("order_number", 0))
    record["order_number"] = number
    return number


def approve(yes: Optional[str] = None) -> int:
    """Let the vault remove at once what left the backup and waits there: after an unusually large departure."""
    import offsite_owner
    try:
        settings = cfg.load(to_copy=True)
        copies = _list_copies()
        leaving = offsite_owner.held_back(copies[:-1], copies[-1]) if copies else []
        if not leaving:
            say("nothing waits: every file the vault may hold is on the newest signed list")
            return EXIT_OK
        if not offsite_owner.confirm(f"{len(leaving)} files left the backup and wait in the vault for 7 days.",
                                     "APPROVE", yes):
            say("nothing was signed")
            return EXIT_OK
        with st.changing_repository_record() as record:
            order = offsite_owner.erase_order(leaving, _next_order(record), copies[-1]["number"])
        offsite_owner.send_order(Shelf.beside(settings.repository), order, settings.owner_key)
    except (cfg.SettingsError, offsite_owner.OwnerError, ResticError) as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    say(f"signed erase order {order['number']} for {len(leaving)} files; the vault removes them on its next run")
    return EXIT_OK


def _follow_rewrite(settings: cfg.Settings, before: dict, after: list[dict]) -> None:
    """A rewritten snapshot has a new ID, and one that lost everything is gone: the list of snapshots made here and
    the sets' records follow. What the erase removed went on purpose, so neither the shrink alarm nor the clean-up
    counts it as gone."""
    after_ids = {s["id"] for s in after}
    new_for = {s["original"]: s["id"] for s in after if s.get("original") in before}
    gone = set(before) - after_ids
    upkeep.remember(added=after_ids - set(before), dropped=gone)
    if not gone:
        return  # nothing was rewritten: the records and the clean-up's baselines stay as they are
    for record in (Record(bset.name) for bset in settings.sets):
        good = record.good
        if good.get("snapshot") in gone:
            record.data["good"] = {**good, "snapshot": new_for.get(good["snapshot"]), "digest": None, "sources": {}}
            record.save()
    with st.changing_repository_record() as repository:
        repository.pop("baselines", None)


def _sign_intent(settings: cfg.Settings, found) -> None:
    """The owner signs what will go before anything goes: the keychain asks V>>. Raises OwnerError otherwise."""
    import offsite_owner
    intent = found.intent()
    trusted = offsite_owner.trusted_owner(settings.vault_signers, settings.repository)
    signature = offsite_owner.sign_intent(intent, settings.owner_key, trusted)
    kept = state_dir() / "erase-intents"
    write_json(kept / f"intent-{intent['number']}.json", intent)  # here only: it names the files
    (kept / f"intent-{intent['number']}.json.sig").write_bytes(signature)


def erase(paths: list[str], yes: Optional[str] = None) -> int:
    """Erase files from every place the backup keeps them (lib/offsite_erase.py). Nothing is removed, here or in the
    repository, until the owner key has signed what will go: the keychain asks V>>. ``yes`` stands in for his typed
    ERASE in a test; the command line has no such option."""
    import offsite_erase
    import offsite_owner
    try:
        settings = cfg.load(to_copy=True)
        open_repository(settings, create=False)
        with held(st.repository_lock(), wait_s=600) as fd:
            restic = Restic(settings.repository, settings.password_file, fd)
            found = offsite_erase.plan(restic, settings, [Path(p).expanduser() for p in paths])
            print(found.describe())
            if not (found.here or found.stored) or not offsite_owner.confirm("This cannot be undone.", "ERASE", yes):
                say("nothing was erased")
                return EXIT_OK
            try:
                _sign_intent(settings, found)
            except offsite_owner.OwnerError as exc:
                say(f"grip-offsite-backup: {exc}")
                say("nothing was erased: every file here and every snapshot is as it was")
                return EXIT_SETTINGS
            left = _erase_now(restic, settings, found)
    except offsite_erase.CannotErase as exc:
        say(f"grip-offsite-backup: {exc}")
        say("nothing was erased: every file here and every snapshot is as it was")
        return EXIT_SETTINGS
    except (cfg.SettingsError, ResticError, Damaged, OSError, InventoryError, Busy) as exc:
        say(f"grip-offsite-backup: the erase stopped: {exc}")
        say("the vault's erase order waits here: run bin/grip-offsite-backup erase --finish" if _waiting().exists()
            else "run it again: what is done stays done")
        return EXIT_FAILING
    for line in left or ["no copy is left in any place this computer can reach"]:
        say(line)
    if found.sharing:
        say(f"{len(found.sharing)} files that share a part of the content stay, and so does that part")
    for line in offsite_erase.NOT_REACHED:
        say(f"not reached: {line}")
    return EXIT_FAILING if left else EXIT_OK


def _erase_now(restic: Restic, settings: cfg.Settings, found) -> list[str]:
    """After the owner's signature: remove from the repository, then here, then order the vault. What this erasure
    removed is the repository listed just before the rewrite, less the repository just after the prune."""
    import offsite_erase
    import offsite_inventory
    shelf, folder = Shelf.beside(settings.repository), settings.repository.rstrip("/").rpartition("/")[2]
    offsite_erase.prune(restic)  # leftovers that have nothing to do with this leave the ordinary way, with 7 days
    snapshots_before = {s["id"]: s for s in restic.snapshots()}
    before = offsite_inventory.repository_paths(shelf, folder)
    upkeep.expect_gone(set(found.by_snapshot))  # before the rewrite: a cut-off run is never taken for damage
    try:
        offsite_erase.rewrite(restic, found)
    finally:  # the records follow what the rewrite did, even when it stopped half way or the prune fails
        _follow_rewrite(settings, snapshots_before, restic.snapshots())
    offsite_erase.prune(restic)
    removed = sorted(before - offsite_inventory.repository_paths(shelf, folder))
    if removed:  # kept here before anything else can fail, so the vault's order is never lost
        waiting = read_json(_waiting())  # an earlier order that still waits goes with this one
        write_json(_waiting(), {"files": sorted(set(waiting.get("files", [])) | set(removed)),
                                "after_list": read_json(st.repository_record()).get("list_number", 0)})
    offsite_erase.remove_here(found)  # the files here go last: a failure above leaves them where they were
    _list_and_order(restic, settings, fresh_list=True)
    return offsite_erase.proof(restic, found)


def _waiting() -> Path:
    """The vault's erase order while it waits here: the repository files an erasure removed, and the newest list
    before it. The vault takes an order only after a list newer than the erasure."""
    return state_dir() / "pending-erase-order.json"


def _list_and_order(restic: Restic, settings: cfg.Settings, fresh_list: bool) -> None:
    """Sign a list (always after an erasure, else only when none is newer than it), then the vault's order for what
    waits here. A list that cannot be signed raises; an order the keychain does not sign keeps waiting."""
    import offsite_owner
    waiting = read_json(_waiting())
    with st.changing_repository_record() as record:
        if fresh_list or record.get("list_number", 0) <= waiting.get("after_list", 0):
            upkeep.check(restic, record, settings.read_back_parts)
            upkeep.publish(settings, record)
        if not waiting:
            return
        if record.get("list_number", 0) <= waiting["after_list"]:
            raise InventoryError("no list newer than the erasure is signed, so the vault's order cannot go yet")
        order = waiting.get("order") or offsite_owner.erase_order(waiting["files"], _next_order(record),
                                                                  record["list_number"])
    write_json(_waiting(), {**waiting, "order": order})
    try:
        offsite_owner.send_order(Shelf.beside(settings.repository), order, settings.owner_key)
    except (offsite_owner.OwnerError, ResticError) as exc:
        say(f"the vault's erase order is NOT signed yet ({exc}). Run: bin/grip-offsite-backup erase --finish")
        return
    _waiting().unlink()
    say(f"signed erase order {order['number']}: the vault removes {len(order['files'])} repository files on its next run")


def finish_erase() -> int:
    """Send the vault's erase order that waits here, after signing a list newer than the erasure when there is none."""
    if not read_json(_waiting()):
        say("no erase order waits to be signed")
        return EXIT_OK
    try:
        settings = cfg.load(to_copy=True)
        open_repository(settings, create=False)
        with held(st.repository_lock(), wait_s=600) as fd:
            _list_and_order(Restic(settings.repository, settings.password_file, fd), settings, fresh_list=False)
    except Damaged as exc:
        say(f"BACKUP DAMAGED: {exc}")
        return EXIT_DAMAGED
    except (cfg.SettingsError, ResticError, InventoryError, Busy, OSError) as exc:
        say(f"grip-offsite-backup: {exc}")
        return EXIT_SETTINGS
    return EXIT_SETTINGS if _waiting().exists() else EXIT_OK


# ── Command line ──────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grip-offsite-backup", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    push_p = sub.add_parser("push", help="copy each set, or the ones named, and prove the copy")
    push_p.add_argument("sets", nargs="*")
    push_p.add_argument("--scheduled", action="store_true", help="do only what is due (the launchd jobs use this)")
    sub.add_parser("status", help="when each set was last proved").add_argument("--json", action="store_true")
    sub.add_parser("list", help="the copies of a set").add_argument("set", nargs="?")
    restore_p = sub.add_parser("restore", help="put a copy into a new or empty folder")
    restore_p.add_argument("set")
    restore_p.add_argument("--to", required=True)
    restore_p.add_argument("--snapshot")
    sub.add_parser("accept", help="a smaller set is the new normal").add_argument("set")
    sub.add_parser("install", help="the launchd jobs, one for each set (macOS)")
    sub.add_parser("uninstall", help="remove the launchd jobs (macOS)")
    sub.add_parser("owner-key", help="make the owner's key, once, in your own terminal")
    sub.add_parser("approve", help="let the vault remove at once what left the backup")
    erase_p = sub.add_parser("erase", help="erase files from every place the backup keeps them")
    erase_p.add_argument("paths", nargs="*")
    erase_p.add_argument("--finish", action="store_true", help="send the vault's erase order that waits here")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))  # restic is then stopped cleanly too
    args = _parser().parse_args(argv)
    if args.command in ("install", "uninstall"):
        import offsite_jobs
        return offsite_jobs.main(args.command)
    handlers = {
        "push": lambda: push(args.sets, args.scheduled),
        "list": lambda: list_copies(args.set),
        "restore": lambda: restore(args.set, Path(args.to).expanduser(), args.snapshot),
        "accept": lambda: accept(args.set),
        "owner-key": owner_key,
        "approve": approve,
        "erase": lambda: finish_erase() if args.finish else erase(args.paths) if args.paths else _parser().error(
            "erase needs the files to erase, or --finish"),
    }
    return handlers.get(args.command, lambda: status(getattr(args, "json", False)))()


if __name__ == "__main__":
    sys.exit(main())
