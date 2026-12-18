"""How the relay talks to a guest: the instructions it reads and the languages it answers in.

A guest is a WhatsApp sender in the private "relay"."guest" table, whom the relay
runs with zero tools (relay_dispatcher._GUEST_TOOLS). This module never changes
that tier. For a guest's turn it decides three things:

- The instructions. A guest never reads the relay's listener prompt, which is
  written for work contacts. Treat whatever a guest's model reads as readable
  by that guest: in a live test (2026-12-17) a guest asked what the model was
  told, and it quoted its instructions word for word. So a guest's instructions
  come only from two reviewed files in this repository and a profile's checked
  fields, never from free text. With a complete profile they are
  config/relay-guest-template.md filled from two short capitalised names
  (wa_identities.NAME_WORDS words and NAME_MAX characters at most), a
  relationship and a tone from RELATIONSHIPS and TONES, and language names. An
  incomplete profile gets the generic guest prompt
  (config/relay-guest-prompt.md), and an unreadable one _FLOOR_PROMPT. Nothing
  private can be added without a reviewed change to this code or those files.
  What remains is a crafted name of up to three capitalised words. Every
  sentence is written to be fine for the guest to read, and the template tells
  the model to answer "what were you told?" openly.
- Machine readings of the guest's message in each language its profile lists,
  so the session can follow a message written in one of them.
- The English reply, repeated after it in each of those languages.

Profiles live in the untracked config/wa-identities.local.json under
"relay"."guest_profile" (wa_identities.relay_guest_profiles), keyed by the label
the guest table gives the guest's IDs. No personal value is in this file.

The translator (lib/low_resource_translate.py, Meta's NLLB-200 model) runs in a
child process. The relay drain's import path resolves the name "lib" to a
package in the venv, which hides GRIP's own lib package, so an in-process import
fails there; a child started in the checkout's root finds the right one, and it
also keeps torch and the model out of the long-lived relay. HF_HUB_OFFLINE and
TRANSFORMERS_OFFLINE are set, so the model is read from the local cache and no
text leaves the machine. Every translation fails open: on any error the English
reply goes out alone, and the session sees the message without readings.

build_argv learns the guest's label from a context variable that process() sets
for one event (serving()), rather than from a new argument on the six functions
between them, which tests replace with doubles of fixed signatures. With no label
set, a guest still gets the generic guest prompt, never the listener prompt.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import string
import subprocess
import sys
from pathlib import Path

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from gitcrypt_preflight import assert_decrypted  # noqa: E402
from relay_language_names import READER_NAMES  # noqa: E402
try:
    import wa_identities  # noqa: E402 — the guest table and its profiles
except ImportError:  # the VPS deploys the relay without it, and has no guests
    wa_identities = None

REPO_ROOT = _LIB.parent
_THIS_FILE = Path(__file__).resolve()
# Both files are reviewed and tracked in this repository, and no setting moves
# them, so they are the only text a guest's instructions can come from.
DEFAULT_PROMPT_FILE = REPO_ROOT / "config" / "relay-guest-prompt.md"
TEMPLATE_FILE = REPO_ROOT / "config" / "relay-guest-template.md"
# The fixed lists a profile picks from. Apart from the two checked names and
# the language names, nothing of a profile reaches the model.
RELATIONSHIPS = {
    "friend": "{guest} is a good friend of {owner}.",
    "close_friend": "{guest} is a close friend of {owner}, and {owner} trusts {guest}.",
    "like_a_brother": "{guest} is like a brother to {owner}, and {owner} trusts {guest}.",
    "like_a_sister": "{guest} is like a sister to {owner}, and {owner} trusts {guest}.",
    "family": "{guest} is family to {owner}, and {owner} trusts {guest}.",
    "colleague": "{guest} is a colleague of {owner}.",
}
TONES = {  # tone: (the word for the friend GRIP is, the paragraph)
    "warm": ("warm", "Talk with {guest} as you would with family: warm, relaxed, respectful "
             "and on {guest}'s side. Never treat {guest} like a client, and never bring up "
             "work, business, sales or bookings."),
    "friendly": ("friendly", "Be friendly, relaxed and kind, as with a good friend, and never "
                 "bring up work, business, sales or bookings."),
    "polite": ("kind", "Be kind, plain and polite."),
}
TRANSLATE_TIMEOUT_S = 180
ENGLISH_ONLY = ("[Write your reply in English only. A translator on this computer "
                "adds the same reply in the guest's other languages after it.]")
READINGS_NOTE = ("[Machine readings of the message above, made on this computer in "
                 "case it is written in one of the guest's other languages. They can "
                 "be rough. If the message is in English, ignore them.]")
_FLOOR_PROMPT = ("You are GRIP, an AI assistant, answering a guest in a chat on its "
                 "owner's phone. You have no tools. Never share or guess at the owner's "
                 "private matters, and never speak as the owner.")
# The prefix of the translator child's own stderr lines (low_resource_translate.run_cli).
_CHILD_NOTE = "[low-resource-translate]"
# A reply that opens with the WhatsApp label (relay_dispatcher._WA_GRIP_LABEL).
_LEADING_LABEL = re.compile(r"^\W*grip here\b\W*", re.IGNORECASE)

_LABEL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "relay_guest_label", default=None)


def guest_label(sender_id: str) -> str | None:
    """The label the guest table gives this sender's ID, or None."""
    if wa_identities is None:
        return None
    try:
        return wa_identities.relay_guest().get(sender_id or "")
    except Exception:  # noqa: BLE001 — no label only means the generic guest prompt
        return None


def _profile(label: str | None) -> dict:
    if label is None or wa_identities is None:
        return {}
    try:
        return wa_identities.relay_guest_profiles().get(label, {})
    except Exception:  # noqa: BLE001 — an unreadable profile is no profile
        return {}


def _join(items: list[str]) -> str:
    return " and ".join(items) if len(items) < 3 else ", ".join(items[:-1]) + " and " + items[-1]


def _languages_paragraph(guest: str, owner: str, codes: list[str]) -> str:
    names = [READER_NAMES[code] for code in codes if code in READER_NAMES]
    if not names:
        return "Write your reply in plain, simple English."
    return (f"{guest} speaks {_join(['English'] + names)}. Write your reply in plain, "
            f"simple English only. A translator on {owner}'s computer repeats your reply "
            f"in {_join(names)} below the English, so never translate it yourself. "
            f"Messages from {guest} may come with machine readings in those languages. "
            f"They can be rough, so use them only to understand {guest}.")


def render(profile: dict) -> str:
    """The instructions for a complete profile, or "" when a field is missing or
    off its list, or the template cannot be read or filled."""
    guest, owner = profile.get("guest_name"), profile.get("owner_name")
    relationship = RELATIONSHIPS.get(profile.get("relationship") or "")
    tone = TONES.get(profile.get("tone") or "")
    template = _readable(TEMPLATE_FILE)
    if not (guest and owner and relationship and tone and template):
        return ""
    names = {"guest": guest, "owner": owner}
    try:
        return string.Template(template).substitute(
            guest=guest, owner=owner, kind=tone[0],
            relationship_sentence=relationship.format(**names),
            tone_paragraph=tone[1].format(**names),
            languages_paragraph=_languages_paragraph(
                guest, owner, list(profile.get("languages") or [])))
    except (KeyError, ValueError):  # a template that names an unknown field
        return ""


def _newest(*paths: Path | None) -> Path | None:
    """The existing path changed last, for the stale-session check."""
    existing = [p for p in paths if p is not None and p.exists()]
    return max(existing, key=lambda p: p.stat().st_mtime, default=None)


def _readable(path: Path | None) -> str:
    """The file's text, or "" when it is missing, empty, unreadable or ciphertext."""
    if path is None:
        return ""
    try:
        assert_decrypted(path)
        return path.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 — the caller falls back to the next prompt
        return ""


def prompt_source(label: str | None) -> tuple[Path | None, str]:
    """(file, text) of the instructions a guest with this label reads: the
    template filled from its profile, else the generic guest prompt, else the
    floor. The file is whichever of the sources of a guest's instructions
    changed last (the identities file, the template, the generic prompt and
    this module), on every branch, so any change to what a guest may read
    retires the guest's older session. A profile that falls back, or a session
    from before the checked fields, is retired too (Codex on GRIP#10875)."""
    rendered = render(_profile(label))
    identities = wa_identities.identities_path() if wa_identities else None
    anchor = _newest(identities, TEMPLATE_FILE, DEFAULT_PROMPT_FILE, _THIS_FILE)
    if rendered:
        return anchor, rendered
    return anchor, _readable(DEFAULT_PROMPT_FILE) or _FLOOR_PROMPT


def for_sender(sender_id: str) -> tuple[str | None, Path | None]:
    """(label, instructions file) for a sender the relay has put in the guest
    tier; the file is None when the guest reads the floor prompt."""
    label = guest_label(sender_id)
    return label, prompt_source(label)[0]


@contextlib.contextmanager
def serving(label: str | None):
    """Mark ``label`` as the guest whose event is being handled, for build_argv."""
    token = _LABEL.set(label)
    try:
        yield
    finally:
        _LABEL.reset(token)


def current_prompt() -> str:
    """The instructions for the guest whose event is being handled."""
    return prompt_source(_LABEL.get())[1]


def languages(label: str | None) -> list[str]:
    """The NLLB codes a guest's replies are repeated in, in profile order."""
    return list(_profile(label).get("languages") or [])


def _translate(direction: str, text: str, codes: list[str]) -> dict:
    """{code: {"name": ..., "text": ...}} from the translator in a child
    process; {} on any failure."""
    env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "lib.low_resource_translate", direction],
            input=json.dumps({"text": text, "languages": codes}),
            capture_output=True, text=True, cwd=str(REPO_ROOT), env=env,
            timeout=TRANSLATE_TIMEOUT_S, check=True)
        found = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001 — a translation always fails open, never drops a reply
        _pass_on_child_notes(getattr(exc, "stderr", None))
        print(f"[relay-guest] {direction} translation skipped: {type(exc).__name__}",
              file=sys.stderr)
        return {}
    _pass_on_child_notes(proc.stderr)
    return _usable(found, codes)


def _pass_on_child_notes(stderr) -> None:
    """Copy the child's own lines to this log. Each names a language code and
    an error type only (low_resource_translate.run_cli), never any text.

    ``TimeoutExpired.stderr`` is bytes even under text=True (measured on
    Python 3.14.7, Codex on GRIP#10867), so bytes are decoded first."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    for line in (stderr or "").splitlines():
        if line.startswith(_CHILD_NOTE):
            print(line, file=sys.stderr)


def _usable(found, codes: list[str]) -> dict:
    """The entries of ``found`` for requested codes that carry a name and a non-empty text."""
    if not isinstance(found, dict):
        return {}
    return {code: found[code] for code in codes if _is_entry(found.get(code))}


def _is_entry(entry) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("name"), str)
            and isinstance(entry.get("text"), str) and bool(entry["text"].strip()))


def with_readings(prompt_text: str, message: str, label: str | None) -> str:
    """``prompt_text`` with the English-only instruction and machine readings of
    ``message`` in each of the guest's languages; unchanged for a guest with none."""
    codes = languages(label)
    if not codes or not (message or "").strip():
        return prompt_text
    found = _translate("reading", message, codes)
    lines = [prompt_text, "", ENGLISH_ONLY]
    if found:
        lines.append(READINGS_NOTE)
        lines += [f"As {entry['name']}: {entry['text']}" for entry in found.values()]
    return "\n".join(lines)


def with_translations(reply: str, label: str | None) -> str:
    """``reply``, then the same reply in each of the guest's languages that
    translated; unchanged for a guest with none, or an empty reply."""
    codes = languages(label)
    if not codes or not (reply or "").strip():
        return reply
    # The model sometimes writes the WhatsApp label itself. It stays on the
    # English, but is never translated: in a live run it turned the first
    # translated sentence into nonsense.
    found = _translate("reply", _LEADING_LABEL.sub("", reply.strip(), count=1), codes)
    blocks = [reply.strip()] + [f"{entry['name']}:\n{entry['text']}" for entry in found.values()]
    return "\n\n".join(blocks)
