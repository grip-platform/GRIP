"""Erase a sensitive file from every place the backup keeps it, for V>> only.

``bin/grip-offsite-backup erase PATH [PATH ...]``, in his own terminal:

1. **Find.** Every file in the sets' folders with the same content as a PATH (so a copy under another name is found).
   In every snapshot, each of those paths, with every version it ever had: one tree is read for each version. Then
   every other path that holds a piece of a version (``restic find --blob``). Such a path goes only where it holds
   the whole content of a version, a copy; a file that shares a part of it stays, and is shown.
2. **Show.** What will go here and in the backup. Nothing happens until he types ERASE.
3. **Sign.** An intent naming the files' SHA-256 and every path is signed with the owner's key, so the keychain asks
   him. Without his click, or without his key, nothing is removed anywhere.
4. **Remove.** First an ordinary prune, so leftovers that have nothing to do with this keep the vault's 7 days. Then
   each snapshot is rewritten without its own paths, a prune takes the pieces out, and the files here go last.
5. **Order.** A new signed list, and an erase order for the vault that names only the repository files this erasure
   removed: the repository is listed just before the rewrite and just after the prune.
6. **Prove.** No snapshot names the paths or holds a copy, no index holds a piece that no kept file needs, no file
   here has the content. Then it names every place it could not reach.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import offsite_settings as cfg  # noqa: E402
from offsite_expire import prune  # noqa: E402,F401  (one prune for the clean-up and the erase)
from offsite_restic import COMPLETE, Restic, ResticError  # noqa: E402
from offsite_state import glob_escape, pattern_line  # noqa: E402

NOT_REACHED = (
    "the vault on the server removes them on its next run, once the new list is in force: `status` shows its receipt",
    "other computers: their own copies of these folders, and any folder a copy was restored into",
    "copies made by other tools: mail, chat, cloud folders, and the older stop-gap copies of the idea lists",
)
BLOBS_PER_FIND = 1000  # about 73 bytes each on a command line: far below any system's limit


def _sha256(file: Path) -> str:
    with open(file, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@dataclass
class Plan:
    here: list = field(default_factory=list)  # files on this computer with the content of a target
    targets: list = field(default_factory=list)  # {"sha256", "size"} of each target that is on this computer
    paths: list = field(default_factory=list)  # the targets' and the copies' own paths, which go from every snapshot
    by_snapshot: dict = field(default_factory=dict)  # snapshot ID -> the paths that go from it
    versions: set = field(default_factory=set)  # the content of each version, as its tuple of pieces
    sharing: set = field(default_factory=set)  # other paths that share a part of the content: they stay
    shared: set = field(default_factory=set)  # the pieces those paths hold: they stay too
    unprintable: set = field(default_factory=set)  # paths holding the content whose names restic shows escaped

    @property
    def stored(self) -> set:
        return set().union(*self.by_snapshot.values()) if self.by_snapshot else set()

    @property
    def pieces(self) -> set:
        return set().union(*self.versions) if self.versions else set()

    def describe(self) -> str:
        lines = [f"On this computer, {len(self.here)} files:"] + [f"  {p}" for p in self.here]
        lines += [f"In the backup, {len(self.stored)} paths in {len(self.by_snapshot)} snapshots:"]
        lines += [f"  {p}" for p in sorted(self.stored)]
        if self.sharing:
            lines += [f"These {len(self.sharing)} files share a part of the content and STAY, with that part:"]
            lines += [f"  {p}" for p in sorted(self.sharing)]
        return "\n".join(lines)

    def intent(self) -> dict:
        """What the owner signs before anything is removed."""
        return {"kind": "erase-intent", "version": 1, "number": int(time.time()), "targets": self.targets,
                "paths": sorted(self.stored), "here": [str(p) for p in self.here]}


def _stored(path: Path) -> str:
    return cfg.Source(path.resolve()).stored


def copies_here(settings: cfg.Settings, targets: list[Path]) -> list[Path]:
    """Every file in the sets' folders whose content is the same as one of ``targets``."""
    wanted = {(t.stat().st_size, _sha256(t)) for t in targets if t.is_file()}
    sizes = {size for size, _ in wanted}
    tops = [s.path for one in settings.sets for s in one.present()]
    found = {t.resolve() for t in targets if t.is_file()}
    for path in itertools.chain.from_iterable(top.rglob("*") if top.is_dir() else [top] for top in tops):
        if path.is_file() and not path.is_symlink() and path.stat().st_size in sizes:
            if (path.stat().st_size, _sha256(path)) in wanted:
                found.add(path.resolve())
    return sorted(found)


def _rows(restic: Restic, args: list[str]) -> list:
    rows = restic.lines(args)
    return rows[0] if rows and isinstance(rows[0], list) else rows  # restic prints one JSON array


def _path_hits(restic: Restic, path: str) -> list[tuple]:
    """Every snapshot that holds this exact path as a file: (snapshot, path, the version's size and times)."""
    return [(group["snapshot"], match["path"], (match.get("size"), match.get("mtime"), match.get("ctime"),
                                                match.get("inode")))
            for group in _rows(restic, ["find", "--no-lock", glob_escape(path)])
            for match in group["matches"] if match.get("type") == "file"]


def _tree(restic: Restic, address: str, by_id: bool = False) -> dict:
    """{name: tuple of pieces} for the files of one folder tree, by snapshot and folder or by the tree's ID."""
    args = ["cat", "blob", address, "--no-lock"] if by_id else ["cat", "tree", address, "--no-lock"]
    tree = json.loads("\n".join(restic.lines(args, as_json=False)))
    return {node["name"]: tuple(node.get("content") or ()) for node in tree["nodes"] if node.get("type") == "file"}


def _versions(restic: Restic, hits: list[tuple]) -> set:
    """The content of every version of the paths: one tree is read for each version, never one for each snapshot.
    restic keeps a file's pieces when its size and times are unchanged, so one version has one list of pieces."""
    first = {}
    for snapshot, path, version in hits:
        first.setdefault((path, version), snapshot)
    found = set()
    for (path, _), snapshot in first.items():
        folder, _, name = path.rpartition("/")
        found.add(_content(_tree(restic, f"{snapshot}:{folder or '/'}"), name))
    return {content for content in found if content}


def _content(tree: dict, name: str) -> tuple:
    """A file's pieces in a folder tree that restic has just named it in. A name that is not there means the repository
    changed meanwhile: the erase stops cleanly, before anything is signed or removed, rather than plan from half."""
    if name not in tree:
        raise ResticError("cat", 1, "the repository changed while the erase read it: run the erase again")
    return tree[name]


def _blob_hits(restic: Restic, pieces: set) -> set:
    """(snapshot, path, folder tree) of every file that holds one of ``pieces``, asked a thousand at a time so the
    command line stays short however large the file is."""
    ordered, hits = sorted(pieces), set()
    for start in range(0, len(ordered), BLOBS_PER_FIND):
        rows = _rows(restic, ["find", "--no-lock", "--blob", *ordered[start:start + BLOBS_PER_FIND]])
        hits |= {(r["snapshot"], r["path"], r["parent_tree"]) for r in rows if r.get("object_type") == "blob"}
    return hits


def _copies_elsewhere(restic: Restic, found: Plan) -> None:
    """Every other path that holds a piece: it goes where it holds a whole version, and stays where it shares a part.
    Each folder tree is read once, by its ID."""
    trees: dict = {}
    for snapshot, path, tree in sorted(_blob_hits(restic, found.pieces)):
        if path in found.by_snapshot.get(snapshot, ()):
            continue
        if not path.isprintable():
            found.unprintable.add(path)  # its folder tree shows the name escaped, so it can never be matched there
            continue
        if tree not in trees:
            trees[tree] = _tree(restic, tree, by_id=True)
        content = _content(trees[tree], path.rpartition("/")[2])
        if content in found.versions:
            found.by_snapshot.setdefault(snapshot, set()).add(path)
        else:
            found.sharing.add(path)
            found.shared |= set(content) & found.pieces


class CannotErase(cfg.SettingsError):
    """A request that erase refuses before it changes anything."""


def _refuse_unprintable(paths: Iterable[str]) -> None:
    """restic 0.19 shows a character it cannot print (a line break, a tab, a zero-width space) escaped in a folder
    tree, so the erase could not match such a name to its pieces, and a line break would also split the rewrite's
    pattern file. Measured on 6 December 2026: "a\\tb" in a tree for a file named "a<tab>b", and the same for a
    private-use character such as U+F8FF and a space other than U+0020, exactly where str.isprintable() is False."""
    unprintable = sorted(path for path in paths if not path.isprintable())
    if unprintable:
        shown = ", ".join(ascii(path) for path in unprintable[:3]) + (" and more" if len(unprintable) > 3 else "")
        raise CannotErase(f"{len(unprintable)} of the paths to erase hold a line break, a tab or another character "
                          f"that restic stores escaped, so the erase cannot match them safely: {shown}")


def plan(restic: Restic, settings: cfg.Settings, targets: list[Path]) -> Plan:
    """Find every copy: here by content; in the backup by path, every version, and by the pieces of each version."""
    if any(t.is_dir() for t in targets):
        raise cfg.SettingsError("erase takes files, not folders: name each file")
    found = Plan(here=copies_here(settings, targets),
                 targets=[{"sha256": _sha256(t), "size": t.stat().st_size} for t in targets if t.is_file()])
    found.paths = sorted({_stored(p) for p in found.here} | {_stored(t) for t in targets})
    _refuse_unprintable(found.paths)
    hits = list(itertools.chain.from_iterable(_path_hits(restic, p) for p in found.paths))
    for snapshot, path, _ in hits:
        found.by_snapshot.setdefault(snapshot, set()).add(path)
    found.versions = _versions(restic, hits)
    if found.pieces:
        _copies_elsewhere(restic, found)
    _refuse_unprintable(found.unprintable)
    return found


def rewrite(restic: Restic, found: Plan) -> None:
    """Rewrite each snapshot without its own paths: snapshots that lose the same paths are rewritten together."""
    groups: dict = {}
    for snapshot, paths in found.by_snapshot.items():
        groups.setdefault(frozenset(paths), []).append(snapshot)
    for paths, snapshots in groups.items():
        with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as patterns:
            patterns.write("".join(pattern_line(p) + "\n" for p in sorted(paths)))
            patterns.flush()
            report = restic.run(["rewrite", "--forget", "--exclude-file", patterns.name, *sorted(snapshots)],
                                removes=True)
        if report.code != COMPLETE:
            raise ResticError("rewrite", report.code, report.message)


def remove_here(found: Plan) -> None:
    for path in found.here:
        path.unlink(missing_ok=True)


def proof(restic: Restic, found: Plan) -> list[str]:
    """What is left, as plain lines. An empty list is the proof that no copy is left in any place this can reach."""
    counts = {p: len(_path_hits(restic, p)) for p in found.paths}
    left = [f"{n} snapshots still hold {p}" for p, n in counts.items() if n]
    if found.pieces:
        copies = Plan(versions=found.versions)
        _copies_elsewhere(restic, copies)
        if copies.by_snapshot:
            left.append(f"{len(copies.stored)} paths in {len(copies.by_snapshot)} snapshots still hold a copy")
        if copies.unprintable:
            left.append(f"{len(copies.unprintable)} paths whose names restic stores escaped hold a piece of the "
                        "content and could not be checked")
        listed = {line.split()[-1] for line in restic.lines(["list", "blobs", "--no-lock"], as_json=False)}
        kept = (found.pieces & listed) - copies.shared  # a piece a staying file shares stays with it, and only that
        if kept:
            holders = ("no file that stays holds them" if not copies.unprintable
                       else "only the files that could not be checked may hold them")
            left.append(f"{len(kept)} pieces of the content are still in the repository, and {holders}")
    still_here = [p for p in found.here if p.exists()]
    if still_here:
        left.append(f"{len(still_here)} files are still on this computer")
    return left
