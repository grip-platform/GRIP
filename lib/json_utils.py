#!/usr/bin/env python3
"""
Safe JSON utilities for GRIP.

Consolidates JSON loading/saving patterns to eliminate DRY violations.
All Python files should use these instead of repeated try/except blocks.

Usage:
    sys.path.insert(0, str(Path.home() / ".claude" / "lib"))
    from json_utils import safe_load_json, safe_save_json, safe_load_jsonl

IMPORTANT: safe_load_json returns `default` on error (file missing, corrupt).
Use `is None` checks, NOT `not data` checks, to distinguish missing files
from files containing falsy values like {} or [].

Every file is read and written as UTF-8, whatever the platform's default
encoding is. On Windows that default is cp1252: a UTF-8 file read with it
came back garbled, or as `default` when it held a byte cp1252 cannot decode.

A UTF-8 byte-order mark at the start of a file is skipped on read, and none is
written. Windows PowerShell 5.1 puts one in front of what it saves with
`-Encoding UTF8`. safe_load_jsonl skips one before and after every record: two
marked files joined byte for byte leave the second file's mark inside the new
file. When the first of the two has no line break at its end, two records share
a line, and safe_load_jsonl reads both.

A file in another encoding is not guessed at. safe_load_json reads strictly:
when the file holds a byte that is not valid UTF-8, it returns `default`.
safe_load_jsonl reads leniently: such a byte becomes U+FFFD, and every line
that still parses is kept.
"""

import json
import re
from pathlib import Path
from typing import Any, List, Union

# The character that a UTF-8 byte-order mark is read as.
_BYTE_ORDER_MARK = "\N{BYTE ORDER MARK}"

# What may stand before, between and after the records of a line: white space and
# byte-order marks. The pattern matches at every position of a text, the empty text
# included, so match() never returns None for it.
_PADDING = re.compile(r"[\s%s]*" % _BYTE_ORDER_MARK)
_DECODER = json.JSONDecoder()


def safe_load_json(path: Union[str, Path], default: Any = None) -> Any:
    """
    Safely load JSON from a file, returning default on any error.

    The file is read as strict UTF-8, with a byte-order mark at its start skipped. A
    byte that is not valid UTF-8 is an error too, so the file then gives `default`.

    Args:
        path: Path to JSON file
        default: Value to return if file doesn't exist or is invalid

    Returns:
        Parsed JSON data or default value

    Note:
        Use `if result is None` to check for missing/corrupt files.
        Do NOT use `if not result` -- empty dicts/lists are valid JSON.
    """
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError, FileNotFoundError, UnicodeDecodeError):
        return default


def safe_save_json(path: Union[str, Path], data: Any, indent: int = 2) -> bool:
    """
    Safely save data as JSON to a file.

    Args:
        path: Path to JSON file
        data: Data to serialise
        indent: Indentation level (default 2)

    Returns:
        True if successful, False otherwise
    """
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=indent, default=str), encoding="utf-8")
        return True
    except (OSError, TypeError):
        return False


def is_git_crypt_encrypted(path: Union[str, Path]) -> bool:
    """
    Check if a file is git-crypt encrypted by reading the magic header.

    Git-crypt encrypted files start with a \\x00GITCRYPT magic header (9 bytes).

    Args:
        path: Path to check

    Returns:
        True if file has git-crypt header, False otherwise
    """
    try:
        with open(path, "rb") as f:
            header = f.read(9)
        return header == b"\x00GITCRYPT"
    except OSError:
        return False


def _records_of(line: str) -> List[Any]:
    """
    The records that one line holds, in order, or none when it holds anything else.

    White space and byte-order marks before, between and after the records are
    skipped. More than one record is read only when each is an object. An object
    ends at its closing brace, so two that share a line can be told apart. A number
    or a word has no such end: `12` is one number or two, and a parser reads the
    date `2026-12-03` as the four numbers 2026, -12, 0 and 3. An array ends at a
    bracket too, but every caller of the reader expects objects, so a line that
    was lost before must not start to give arrays.
    """
    records = []
    position = _PADDING.match(line).end()
    while position < len(line):
        try:
            value, position = _DECODER.raw_decode(line, position)
        except json.JSONDecodeError:
            return []
        records.append(value)
        position = _PADDING.match(line, position).end()
    if len(records) > 1 and not all(isinstance(value, dict) for value in records):
        return []
    return records


def safe_load_jsonl(path: Union[str, Path]) -> List[Any]:
    """
    Safely load JSONL (JSON Lines) from a file.

    The file is read as lenient UTF-8: a byte that is not valid UTF-8 becomes U+FFFD,
    and every line that still parses is kept. White space and byte-order marks
    before, between and after the records of a line are skipped.

    A line may hold more than one record. Two files joined byte for byte leave such
    a line when the first has no line break at its end. Each record is then read, in
    order, when every one of them is an object. A line that holds anything else
    besides records is lost whole, like any line that does not parse.

    Args:
        path: Path to JSONL file

    Returns:
        The records in file order, or an empty list when the file cannot be read.
        A record is an object as a rule, but a line that holds one array, number,
        text or null gives that value as it is.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").strip().split('\n')
        results = []
        for line in lines:
            results.extend(_records_of(line))
        return results
    except (OSError, FileNotFoundError, UnicodeDecodeError):
        return []


