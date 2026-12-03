"""Supplier-name keys, rule ``name-norm/1``: which published spellings group together.

A key groups spellings of one tenant into a **provisional name grouping**, not a
verified legal entity: two companies can share a name. The rule unifies only
differences that don't change a name (case, spacing, punctuation, Latin diacritics, a
pinned set of apostrophes, ``&`` against ``and``, legal-form spellings) and keeps
everything else apart: legal forms, qualifiers, symbols, digits, compatibility forms.

Names with any non-Latin letter skip the folding: their key is the NFC spelling with
whitespace collapsed (``EXACT_ONLY``), because stripping marks from other scripts can
change a word. The two branches carry different prefixes, so they never pool. A name
with no letter or digit, or whose key is too long to index, gets no key at all.

The rule is frozen: changing a step, the apostrophe set, the legal forms, the
placeholder list or the Unicode database is a new rule version, never an in-place edit.
The fingerprint below proves which rule a key came from.
"""

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

RULE_VERSION: Final = "name-norm/1"
MAX_KEY_BYTES: Final = 1000
"""Above this a key is excluded, never truncated or hashed (the index limit is 2,704)."""

APOSTROPHES: Final = frozenset("'\u2018\u2019\u02bc`\u00b4")
"""Deleted, and ignored when choosing the branch (U+02BC is a letter by category)."""

LEGAL_FORMS: Final = (
    (("public", "limited", "company"), "plc"),
    (("limited", "liability", "partnership"), "llp"),
    (("limited",), "ltd"),
    (("l", "t", "d"), "ltd"),
    (("p", "l", "c"), "plc"),
    (("l", "l", "p"), "llp"),
)
"""Legal-form spellings, matched on the final tokens only, longest first. A legal form is
never dropped: ``acme ltd`` and ``acme llp`` stay two keys."""

PLACEHOLDERS: Final[frozenset[str]] = frozenset()
"""Normalized keys that stand for no particular payee (e.g. "various"): excluded, so they
never pool unrelated payees. Approved empty for ``name-norm/1`` after discovery (R43)."""

EXPECTED_FINGERPRINT: Final[str | None] = (
    "bdb70b4621066e11574ad03db140f836838d82a4f9309c8b233cc3e222d0d403"
)
"""The approved, frozen rule's fingerprint (owner, R43, 2026-12-03: empty placeholder
list, Unicode 15.0.0). Nothing writes resolution records unless the running rule matches
(see :func:`require_frozen`); any change needs a new rule version and a new approval."""

_NORMALIZED = "n:"
_EXACT_ONLY = "x:"


class Mode(StrEnum):
    """Which branch made the key."""

    NORMALIZED = "NORMALIZED"
    EXACT_ONLY = "EXACT_ONLY"
    NONE = "NONE"


class Exclusion(StrEnum):
    """Why a spelling has no key."""

    NO_ALNUM = "NO_ALNUM"
    KEY_TOO_LONG = "KEY_TOO_LONG"


class RuleNotFrozenError(Exception):
    """The running rule isn't the approved, frozen one."""


@dataclass(frozen=True, slots=True)
class NameKey:
    """A spelling's key, or why it has none.

    Attributes:
        mode (Mode): The branch; ``NONE`` exactly when there is no key.
        key (str | None): The key, prefixed by its branch.
        exclusion (Exclusion | None): Why there is no key.
    """

    mode: Mode
    key: str | None
    exclusion: Exclusion | None

    @property
    def placeholder(self) -> bool:
        """Whether the key is on the reviewed placeholder list.

        Returns:
            bool: True for a placeholder key.
        """
        return self.key is not None and self.key in PLACEHOLDERS


def _is_letter(char: str) -> bool:
    return unicodedata.category(char).startswith("L")


def _has_alnum(text: str) -> bool:
    return any(unicodedata.category(c)[0] in "LN" for c in text)


def _latin(text: str) -> bool:
    # Python has no Script property; every Latin letter's name starts with "LATIN ".
    # Full-width forms ("FULLWIDTH LATIN ...") don't, so they stay exact.
    return all(
        not _is_letter(c) or unicodedata.name(c, "").startswith("LATIN ")
        for c in text
        if c not in APOSTROPHES
    )


def _blank(char: str) -> bool:
    category = unicodedata.category(char)
    return category[0] == "Z" or category in ("Cc", "Cf")


def _collapse(text: str) -> str:
    # Controls, format characters and every kind of space become single plain spaces.
    mapped = "".join(" " if _blank(c) else c for c in text)
    return " ".join(part for part in mapped.split(" ") if part)


def _legal_form(tokens: list[str]) -> list[str]:
    for spelling, form in LEGAL_FORMS:
        size = len(spelling)
        if len(tokens) > size and tuple(tokens[-size:]) == spelling:
            return [*tokens[:-size], form]
    return tokens


def _normalized(name: str) -> str:
    text = unicodedata.normalize("NFD", "".join(c for c in name if c not in APOSTROPHES))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn").lower()
    text = text.replace("&", " and ")
    text = "".join(" " if unicodedata.category(c).startswith("P") else c for c in text)
    return " ".join(_legal_form(_collapse(text).split(" ")))


def _ascii_table() -> dict[int, str | None]:
    # The general path's per-character steps for code points 0-127, from the same
    # Unicode categories: apostrophes deleted; punctuation, spaces and controls become
    # spaces. "&" is replaced before the table applies, as in the general path.
    table: dict[int, str | None] = {}
    for point in range(128):
        char = chr(point)
        category = unicodedata.category(char)
        if char in APOSTROPHES:
            table[point] = None
        elif char != "&" and (category[0] in "PZ" or category in ("Cc", "Cf")):
            table[point] = " "
    return table


_ASCII = _ascii_table()


def _ascii_normalized(name: str) -> str:
    # The same result as _normalized for an ASCII name: every ASCII letter is Latin, NFD
    # leaves ASCII unchanged and there are no combining marks, so only lower-casing,
    # "&", the table above and the legal-form step remain.
    text = name.lower().replace("&", " and ").translate(_ASCII)
    return " ".join(_legal_form([part for part in text.split(" ") if part]))


def name_key(name: str) -> NameKey:
    """Return a published spelling's key under ``name-norm/1``.

    Pure and deterministic for a given Unicode database (pinned by the fingerprint).
    ASCII names take a table-driven path with the same result as the general one (proved
    by a differential test); everything else takes the general path.

    Args:
        name (str): The payment's stored supplier name (already trimmed by
            normalization), never a blank or redacted one.

    Returns:
        NameKey: The key, or the exclusion that replaces it.
    """
    return _key(name, fast=True)


def _key(name: str, fast: bool) -> NameKey:
    if fast and name.isascii():
        mode, prefix, text = Mode.NORMALIZED, _NORMALIZED, _ascii_normalized(name)
    elif _latin(name):
        mode, prefix, text = Mode.NORMALIZED, _NORMALIZED, _normalized(name)
    else:
        mode, prefix, text = (
            Mode.EXACT_ONLY,
            _EXACT_ONLY,
            _collapse(unicodedata.normalize("NFC", name)),
        )
    if not _has_alnum(text):
        return NameKey(Mode.NONE, None, Exclusion.NO_ALNUM)
    key = prefix + text
    if len(key.encode("utf-8")) > MAX_KEY_BYTES:
        return NameKey(Mode.NONE, None, Exclusion.KEY_TOO_LONG)
    return NameKey(mode, key, None)


def fingerprint() -> str:
    """Return the fingerprint of the rule as it runs here.

    Covers the rule version, every pinned table, the placeholder list and the Unicode
    database; any change gives a different value.

    Returns:
        str: SHA-256, hex.
    """
    spec = {
        "rule": RULE_VERSION,
        "steps": [
            "apostrophes deleted and exempt from branch choice",
            "branch: any non-LATIN letter -> exact-only NFC",
            "NFD; drop Mn; lower; & -> and; P* -> space",
            "Z*, Cc, Cf -> space; collapse; trim",
            "legal-form spelling on final tokens",
            "no letter or digit -> NO_ALNUM; utf-8 bytes > max -> KEY_TOO_LONG",
        ],
        "apostrophes": sorted(ord(c) for c in APOSTROPHES),
        "legal_forms": [[list(s), f] for s, f in LEGAL_FORMS],
        "prefixes": [_NORMALIZED, _EXACT_ONLY],
        "max_key_bytes": MAX_KEY_BYTES,
        "placeholders": sorted(PLACEHOLDERS),
        "unicode": unicodedata.unidata_version,
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def require_frozen(expected: str | None = EXPECTED_FINGERPRINT) -> str:
    """Refuse unless the running rule is the approved, frozen one.

    Args:
        expected (str | None): The approved fingerprint; None means not frozen yet.

    Returns:
        str: The fingerprint, when it matches.

    Raises:
        RuleNotFrozenError: No approved fingerprint, or the running rule differs (for
            example a different Unicode database).
    """
    actual = fingerprint()
    if expected is None or actual != expected:
        raise RuleNotFrozenError
    return actual
