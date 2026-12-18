"""Pure text handling for the AI boundary: pieces, batches, spans, redaction, escaping.

No I/O. Prompt Shields limits count UTF-16 units (they never undercount code points);
PII offsets are code points, which is what Python string indices are.
"""

import bisect
import itertools
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

SHIELD_PIECE = 9_500
SHIELD_OVERLAP = 500
SHIELD_DOCS_PER_CALL = 5
SHIELD_CHARS_PER_CALL = 10_000
PII_PIECE = 4_800
PII_OVERLAP = 200
PII_DOCS_PER_CALL = 5
RECORD_CHARS = 1_000

# Single angle quotation marks: they look alike to a reader but close no block.
_ESCAPES = str.maketrans({"<": "\u2039", ">": "\u203a"})


class PiiCategory(StrEnum):
    """The fixed redaction labels. A provider category outside this set becomes OTHER."""

    PERSON = "PERSON"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    ADDRESS = "ADDRESS"
    BANK_ACCOUNT = "BANK_ACCOUNT"
    ID_NUMBER = "ID_NUMBER"
    OTHER = "OTHER"


@dataclass(frozen=True)
class Span:
    """A half-open range ``[start, end)`` of code points in one original text.

    Attributes:
        start (int): First code point.
        end (int): One past the last code point.
        category (PiiCategory): What it is.
    """

    start: int
    end: int
    category: PiiCategory


def utf16_length(text: str) -> int:
    """Count UTF-16 units, the unit the Prompt Shields limits are checked in.

    Args:
        text (str): Any text.

    Returns:
        int: Its UTF-16 length; an astral character counts two.
    """
    return sum(2 if ord(c) > 0xFFFF else 1 for c in text)


def _windows(
    text: str, size: int, overlap: int, width: Callable[[str], int]
) -> list[tuple[int, int]]:
    if not text:
        return []
    prefix = list(itertools.accumulate((width(c) for c in text), initial=0))
    windows: list[tuple[int, int]] = []
    start = 0
    while True:
        # Cut only between code points, so an astral character is never split.
        end = bisect.bisect_right(prefix, prefix[start] + size) - 1
        windows.append((start, end))
        if end >= len(text):
            return windows
        start = max(bisect.bisect_left(prefix, prefix[end] - overlap), start + 1)


def shield_pieces(text: str) -> list[str]:
    """Split text into Prompt Shields pieces: at most 9,500 UTF-16 units, 500 overlapping.

    Args:
        text (str): One untrusted item.

    Returns:
        list[str]: The pieces in order; none for empty text.
    """
    return [text[s:e] for s, e in _windows(text, SHIELD_PIECE, SHIELD_OVERLAP, _utf16_width)]


def pii_pieces(text: str) -> list[tuple[int, str]]:
    """Split text into PII pieces: at most 4,800 code points, 200 overlapping.

    Args:
        text (str): One untrusted text.

    Returns:
        list[tuple[int, str]]: Each piece with its code-point offset in ``text``.
    """
    return [(s, text[s:e]) for s, e in _windows(text, PII_PIECE, PII_OVERLAP, _one)]


def shield_batches(documents: Sequence[str]) -> list[list[str]]:
    """Group pieces into calls of at most 5 documents and 10,000 UTF-16 units.

    Args:
        documents (Sequence[str]): Pieces, each within :data:`SHIELD_PIECE`.

    Returns:
        list[list[str]]: The batches, in order.
    """
    batches: list[list[str]] = []
    used = 0
    for document in documents:
        width = utf16_length(document)
        if (
            not batches
            or len(batches[-1]) == SHIELD_DOCS_PER_CALL
            or used + width > SHIELD_CHARS_PER_CALL
        ):
            batches.append([])
            used = 0
        batches[-1].append(document)
        used += width
    return batches


def merge_spans(spans: Sequence[Span]) -> list[Span]:
    """Merge spans that overlap or touch, so redaction labels never nest.

    Args:
        spans (Sequence[Span]): Spans in any order.

    Returns:
        list[Span]: Disjoint spans in order. A merge of different categories is OTHER.
    """
    merged: list[Span] = []
    for span in sorted(spans, key=lambda s: (s.start, s.end)):
        if merged and span.start <= merged[-1].end:
            last = merged[-1]
            category = last.category if last.category == span.category else PiiCategory.OTHER
            merged[-1] = Span(last.start, max(last.end, span.end), category)
        else:
            merged.append(span)
    return merged


def redact(text: str, spans: Sequence[Span]) -> str:
    """Replace each span with its label, working from the end so offsets stay valid.

    Args:
        text (str): The original text.
        spans (Sequence[Span]): Disjoint spans from :func:`merge_spans`.

    Returns:
        str: The redacted text.
    """
    parts: list[str] = []
    end = len(text)
    for span in sorted(spans, key=lambda s: s.start, reverse=True):
        parts.append(text[span.end : end])
        parts.append(f"[{span.category.value}]")
        end = span.start
    parts.append(text[:end])
    return "".join(reversed(parts))


def escape(text: str) -> str:
    """Replace angle brackets so untrusted text can't open or close a wrapper block.

    Args:
        text (str): Redacted untrusted text.

    Returns:
        str: The text with ``<`` and ``>`` as single angle quotation marks.
    """
    return text.translate(_ESCAPES)


def text_records(text: str) -> int:
    """Count billing text records for one submitted document or prompt.

    Args:
        text (str): The text sent.

    Returns:
        int: ``ceil(UTF-16 length / 1000)``, at least 1, so it never undercounts.
    """
    return max(1, math.ceil(utf16_length(text) / RECORD_CHARS))


def _utf16_width(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


def _one(_: str) -> int:
    return 1
