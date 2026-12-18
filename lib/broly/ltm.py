"""
Broly Long-Term Memory - Dual-write to broly-ltm.md + embeddings.

Concept: a collaborator (compressed information language specification)
Implementation: GRIP framework

LTM persists across sessions via two backends:
    1. broly-ltm.md (human-readable, always available)
    2. EmbeddingEngine (semantic search, optional)

Writes go to ``broly-ltm.md``, NOT to MEMORY.md. LTM entries therefore no
longer take part in the session-start auto-memory injection: MEMORY.md has
limited room, so an entry appended there took the place of a curated pointer
rather than adding one. Entries reach a session through :meth:`recall`, not
through automatic loading. MEMORY.md is still read for entries written by
the pre-store writer, and is migrated into the store on first access.

Both files sit in the project's memory folder, the one Claude Code itself
uses: ``<CLAUDE_DIR>/projects/<name>/memory``. CLAUDE_DIR comes from
lib/claude_dir.py each time the path is resolved, and the shared encoder in
lib/path_encoding.py names the folder, so on Windows the name keeps no drive
colon, backslash or space. Both files are read and written as UTF-8, and the
store's lines end in LF, on every system. Files under the folder's pre-2.0
name, which kept spaces, are still read and never written, so entries stored
there on macOS or Linux stay findable.

Available at fork+ power levels.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# The shared helpers in lib/: CLAUDE_DIR, the file lock and the folder encoder.
sys.path.insert(0, str(Path(__file__).parent.parent))
from claude_dir import get_claude_dir  # noqa: E402
from file_lock import FileLock  # noqa: E402
from path_encoding import encode_project_path, project_slug_candidates  # noqa: E402

# LTM entries are written here, as a sibling of MEMORY.md — never into
# MEMORY.md itself. MEMORY.md is the always-loaded index the harness reads at
# session start, and it has room for a limited number of lines. An append there
# therefore does not add an entry. It takes the place of a curated pointer, which
# then moves to an archive file (lib/memory_index_archive.py). The store is searched
# by recall() and loaded by nothing, so LTM can grow without costing session context.
LTM_STORE_FILENAME = "broly-ltm.md"

# Written into the store the first time legacy MEMORY.md entries are copied
# across, so the migration runs at most once per project.
_MIGRATION_MARKER = "<!-- broly-ltm: migrated legacy entries from MEMORY.md -->"


def _encode_project_path(project_path: str) -> str:
    """Name a project's folder under ``projects/`` the way Claude Code names it.

    Delegates to the shared encoder in lib/path_encoding.py: each slash of
    either kind, colon, dot and space becomes '-'. The old local formula
    turned only '/' and '.' into '-'. Git for Windows prints the repository as
    ``C:/Users/<name>/.grip``, so the name kept its drive colon and its space,
    and pathlib read it as a path on drive C: and dropped the drive. The
    memory file then pointed into ``projects/-Users-<name>--grip``, a folder no
    session uses (GRIP#6821).

    Examples::

        >>> _encode_project_path("~/my-project")
        '-Users-you-my-project'
        >>> _encode_project_path("~/.claude")
        '-Users-you--claude'
        >>> _encode_project_path("~/my.app")
        '-home-you-my-app'
        >>> _encode_project_path("C:~ Last/.grip")
        'C--Users-you-Last--grip'

    Args:
        project_path: Absolute filesystem path, with either kind of slash.

    Returns:
        Encoded directory name string.
    """
    return encode_project_path(project_path)


def _get_git_root() -> Optional[str]:
    """Detect the git repository root via ``git rev-parse``.

    Git prints the path as UTF-8, so the output is decoded as UTF-8. With
    Python's default on Windows, cp1252, a path holding a byte cp1252 cannot
    decode, such as the second byte of U+014D, left ``stdout`` as None, and
    the ``.strip()`` below raised an error that none of these handlers catch.

    errors="replace" turns a byte UTF-8 cannot decode, such as one in a Linux
    directory name, into U+FFFD. The decode then raises nothing, and the root
    still comes back and names the same folder on every call.

    Returns:
        Absolute path to repo root, or None if not in a git repo or git
        is unavailable.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except subprocess.TimeoutExpired:
        pass  # slow filesystem
    except FileNotFoundError:
        pass  # git not installed
    except OSError:
        pass  # permission or other OS error
    return None


def _project_path() -> str:
    """The project LTM belongs to, scoped the way Claude Code scopes it.

    Resolution order:
        1. ``git rev-parse --show-toplevel`` (matches Claude Code's repo-root scoping)
        2. ``os.getcwd()`` fallback (for non-git directories)
    """
    return _get_git_root() or os.getcwd()


def _resolve_project_memory_path(project_path: Optional[str] = None) -> Path:
    """Resolve the native Claude Code project-scoped memory path.

    Combines git root detection with path encoding to produce the same
    directory path that Claude Code uses for auto-memory storage.

    The resolved MEMORY.md is the same file Claude Code loads (first 200
    lines) at session start. LTM does NOT write here — that truncation is
    why it must not. The path is resolved to locate the memory directory,
    which is where :data:`LTM_STORE_FILENAME` lives, and to read entries the
    pre-store writer left behind.

    CLAUDE_DIR is read on each call, not once at import. The old
    ``Path.home() / ".claude"`` ignored CLAUDE_DIR, which on Windows is
    ``~/.grip``, and a value frozen at import would pin a test run to the real
    install, where a ``BrolyMemory`` built with no path writes its store.

    Args:
        project_path: The project's path; :func:`_project_path` when omitted.

    Returns:
        Path to ``<CLAUDE_DIR>/projects/{encoded}/memory/MEMORY.md``
    """
    encoded = _encode_project_path(project_path or _project_path())
    return get_claude_dir() / "projects" / encoded / "memory" / "MEMORY.md"


def _legacy_files(project_path: str) -> List[Path]:
    """LTM's files under the folder's pre-2.0 name: read, never written.

    The old local formula kept spaces in the name, so on macOS or Linux a
    project path holding a space gave a folder Claude Code does not use, and
    LTM kept its store and its old MEMORY.md entries there. Recall and the
    statistics still read those files, so no stored entry is orphaned. On
    Windows the old name was an absolute path, and project_slug_candidates
    offers no old name for it.
    """
    files: List[Path] = []
    for slug in project_slug_candidates(project_path)[1:]:
        folder = get_claude_dir() / "projects" / slug / "memory"
        files += [folder / LTM_STORE_FILENAME, folder / "MEMORY.md"]
    return files


def _read_text(path: Path) -> str:
    """Read the store or MEMORY.md as UTF-8, the encoding both are written in.

    errors="replace" keeps one foreign byte from hiding the whole file. These
    readers only search, count and copy, and every caller swallows errors, so
    a strict decode would turn one bad byte into an entry silently missing.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _entries_in(path: Path) -> List[str]:
    """The ``###`` entries in one file, each stripped; none if it is missing or unreadable.

    Stripping makes an entry and the migration's copy of it compare equal: the
    copy keeps the text and normalises only the whitespace at its end.
    """
    if not path.exists():
        return []
    try:
        sections = _read_text(path).split("\n### ")[1:]
    except Exception:
        return []
    return [s.strip() for s in sections if s.strip()]


def _append_text(path: Path, text: str) -> None:
    """Append to the store under its file lock, as UTF-8 with LF line ends.

    The lock is on the store itself. Nothing rewrites the store, so its appends only
    have to wait for each other.
    """
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path):
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(text if text.endswith("\n") else text + "\n")
            f.flush()
            os.fsync(f.fileno())


class LongTermMemory:
    """
    Persistent memory via broly-ltm.md + embedding storage.

    Store: writes to both broly-ltm.md and the embeddings DB — never to
        MEMORY.md, which is the always-loaded index and has limited room.
    Recall: hybrid search across both backends, plus a legacy read of
        MEMORY.md for entries the pre-store writer left there, and of
        any files under the folder's pre-2.0 name (see _legacy_files).
    """

    def __init__(self, memory_file: Optional[Path] = None):
        self._legacy_files: List[Path] = []
        if not memory_file:
            project_path = _project_path()
            memory_file = _resolve_project_memory_path(project_path)
            self._legacy_files = _legacy_files(project_path)
        self._memory_file = memory_file
        self._ltm_store = self._memory_file.parent / LTM_STORE_FILENAME
        self._migrated = False
        self._engine = None
        self._engine_available = False
        self._init_engine()

    def _init_engine(self) -> None:
        """Try to initialize the embedding engine."""
        try:
            if str(Path(__file__).resolve().parent.parent) not in sys.path:  # own lib (GRIP#9857)
                sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from embeddings import get_engine  # W5(a): dispatch via get_engine()
            self._engine = get_engine()
            self._engine_available = True
        except (ImportError, Exception):
            self._engine_available = False

    def store(
        self,
        key: str,
        value: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Store a memory in LTM (dual-write).

        Args:
            key: Memory identifier/topic
            value: Memory content
            metadata: Optional metadata dict

        Returns:
            True if at least one backend succeeded
        """
        success = False

        # Backend 1: the LTM store (never the always-loaded index)
        try:
            self._append_to_store(key, value)
            success = True
        except Exception:
            pass

        # Backend 2: Embeddings
        if self._engine_available and self._engine:
            try:
                self._engine.store_embedding(
                    text=f"{key}: {value}",
                    embed_type="ltm",
                    metadata=json.dumps({
                        "key": key,
                        "source": "broly_ltm",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        **(metadata or {}),
                    }),
                )
                success = True
            except Exception:
                pass

        return success

    def recall(
        self,
        query: str,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        Recall memories matching a query.

        Uses hybrid search if embeddings available, falls back to text
        search across the LTM store (and, for legacy entries, MEMORY.md).
        """
        results = []

        # Try semantic search first
        if self._engine_available and self._engine:
            try:
                hits = self._engine.search_hybrid(
                    query_text=query,
                    embed_type="ltm",
                    limit=limit,
                )
                for hit in hits:
                    results.append({
                        "content": hit.get("content", ""),
                        "score": hit.get("rrf_score", hit.get("similarity", 0.0)),
                        "metadata": hit.get("metadata"),
                        "source": "embeddings",
                    })
            except Exception:
                pass

        # Fallback: text search across the store + legacy MEMORY.md
        if not results:
            results = self._search_store(query, limit)

        return results[:limit]

    def _append_to_store(self, key: str, value: str) -> None:
        """Append a memory entry to the LTM store.

        Writes to ``broly-ltm.md``, never to MEMORY.md. See
        :data:`LTM_STORE_FILENAME` for why appending to the always-loaded
        index destroys entries rather than adding them.
        """
        self._ltm_store.parent.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        entry = f"\n### {key} ({timestamp})\n{value}\n"

        _append_text(self._ltm_store, entry)

    def _migrate_legacy_once(self) -> None:
        """Copy legacy ``###`` entries out of MEMORY.md into the store, once.

        Reading MEMORY.md is not enough to keep legacy entries reachable.
        Lines that a full index has no room for move to an archive file
        (lib/memory_index_archive.py), which this store does not read. Until
        2026-12-04 they were cut from the bottom for good, and the bottom is
        where the old writer appended its entries.

        Copying cannot surface anything that was not already searchable:
        :meth:`_search_store` already reads the whole of MEMORY.md, so the
        migration changes durability, never visibility. MEMORY.md itself is
        never modified. The marker makes this idempotent, and it is written
        even when there is nothing to copy so the scan runs at most once.
        """
        if self._migrated:
            return
        self._migrated = True

        try:
            store_text = (
                _read_text(self._ltm_store) if self._ltm_store.exists() else ""
            )
            if _MIGRATION_MARKER in store_text:
                return

            sections = []
            if self._memory_file.exists():
                legacy = _read_text(self._memory_file)
                sections = [s for s in legacy.split("\n### ")[1:] if s.strip()]

            payload = "".join(f"\n### {s.rstrip()}\n" for s in sections)
            self._ltm_store.parent.mkdir(parents=True, exist_ok=True)
            _append_text(self._ltm_store, f"{_MIGRATION_MARKER}\n{payload}")
        except Exception:
            pass

    def _search_store(self, query: str, limit: int) -> List[Dict[str, Any]]:
        """Text search across the LTM store, with a legacy read fallback.

        Searches ``broly-ltm.md`` first, then MEMORY.md, then any file under
        the folder's pre-2.0 name (see :func:`_legacy_files`). Installs
        predating the store have LTM entries written into MEMORY.md by the
        old writer, and those must stay reachable — so MEMORY.md is still
        READ, it is just never written to again.

        Results are deduplicated by content: an entry stored before the
        migration and again after it exists in both files, and without this
        one logical memory would be returned twice at identical scores.
        """
        self._migrate_legacy_once()

        sources = [(self._ltm_store, "store"), (self._memory_file, "memory_file")]
        sources += [(path, "legacy_folder") for path in self._legacy_files]
        results: List[Dict[str, Any]] = []
        for path, source in sources:
            results.extend(self._search_one_file(path, query, source))

        results.sort(key=lambda r: r["score"], reverse=True)

        deduped: List[Dict[str, Any]] = []
        seen = set()
        for result in results:
            if result["content"] in seen:
                continue
            seen.add(result["content"])
            deduped.append(result)

        return deduped[:limit]

    def _search_one_file(self, path: Path, query: str, source: str) -> List[Dict[str, Any]]:
        """Score ``###``-delimited sections of one file against a query.

        Matches sections containing ALL query words (AND logic).
        Exact substring match scores higher than per-word match.

        ``source`` names the file the hit came from, so a caller can tell a
        store hit ("store") from a MEMORY.md hit ("memory_file") or a hit
        from a file under the folder's pre-2.0 name ("legacy_folder").
        """
        if not path.exists():
            return []

        results = []
        query_lower = query.lower()
        query_words = [w for w in query_lower.split() if len(w) >= 2]

        try:
            content = _read_text(path)
            sections = content.split("\n### ")

            for section in sections:
                section_lower = section.lower()
                # Exact substring match (highest relevance)
                if query_lower in section_lower:
                    results.append({
                        "content": section.strip()[:500],
                        "score": 0.8,
                        "metadata": None,
                        "source": source,
                    })
                elif query_words:
                    # Per-word match: all words must be present
                    matched = sum(1 for w in query_words if w in section_lower)
                    if matched == len(query_words):
                        results.append({
                            "content": section.strip()[:500],
                            "score": 0.5 + (0.2 * matched / max(len(query_words), 1)),
                            "metadata": None,
                            "source": source,
                        })
        except Exception:
            pass

        # Ranking is the caller's job — it merges results across files first.
        return results

    def get_stats(self) -> Dict[str, Any]:
        """Get LTM statistics.

        ``file_entries`` counts the distinct ``###`` entries in the store, the
        legacy MEMORY.md and any file under the folder's pre-2.0 name. The
        migration copies MEMORY.md's entries into the store, so the same entry
        can sit in two files; it counts once, as :meth:`_search_store`
        returns it once.
        """
        entries = set()
        for path in (self._ltm_store, self._memory_file, *self._legacy_files):
            entries.update(_entries_in(path))

        return {
            "memory_file": str(self._memory_file),
            "ltm_store": str(self._ltm_store),
            "file_entries": len(entries),
            "embeddings_available": self._engine_available,
        }
