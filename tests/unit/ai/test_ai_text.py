"""Pure text helpers of the AI boundary: pieces, batches, spans, escaping, text records."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from spa.app.ai import PiiCategory
from spa.app.ai_text import (
    PII_OVERLAP,
    PII_PIECE,
    SHIELD_DOCS_PER_CALL,
    SHIELD_OVERLAP,
    SHIELD_PIECE,
    Span,
    escape,
    merge_spans,
    pii_pieces,
    redact,
    shield_batches,
    shield_pieces,
    text_records,
    utf16_length,
)

ASTRAL = "\U0001f600"  # one code point, two UTF-16 units


def test_short_text_is_one_piece() -> None:
    assert shield_pieces("abc") == ["abc"]


def test_empty_text_has_no_pieces() -> None:
    assert shield_pieces("") == []
    assert pii_pieces("") == []


def test_shield_pieces_bound_utf16_length_and_overlap() -> None:
    text = "x" * 20_000
    pieces = shield_pieces(text)
    assert all(utf16_length(p) <= SHIELD_PIECE for p in pieces)
    assert pieces[0] == text[:SHIELD_PIECE]
    # The next piece starts SHIELD_OVERLAP before the previous one ended.
    assert pieces[1] == text[SHIELD_PIECE - SHIELD_OVERLAP : 2 * SHIELD_PIECE - SHIELD_OVERLAP]


def test_shield_pieces_never_split_an_astral_character() -> None:
    text = ASTRAL * 6_000  # 12,000 UTF-16 units
    pieces = shield_pieces(text)
    assert len(pieces) == 2
    assert all(utf16_length(p) <= SHIELD_PIECE for p in pieces)
    assert all(set(p) == {ASTRAL} for p in pieces)


@given(st.text(min_size=1, max_size=30_000))
def test_shield_pieces_cover_the_text(text: str) -> None:
    pieces = shield_pieces(text)
    assert "".join(pieces) != "" and text.startswith(pieces[0]) and text.endswith(pieces[-1])
    assert all(p in text for p in pieces)
    assert all(utf16_length(p) <= SHIELD_PIECE for p in pieces)


def test_pii_pieces_carry_code_point_offsets() -> None:
    text = "a" * 10_000
    pieces = pii_pieces(text)
    assert [start for start, _ in pieces] == [
        0,
        PII_PIECE - PII_OVERLAP,
        2 * (PII_PIECE - PII_OVERLAP),
    ]
    assert all(text[start : start + len(piece)] == piece for start, piece in pieces)
    assert all(len(piece) <= PII_PIECE for _, piece in pieces)
    assert pieces[-1][0] + len(pieces[-1][1]) == len(text)


def test_shield_batches_respect_document_and_character_limits() -> None:
    docs = ["d" * 9_000, "e" * 900, "f" * 200, "g", "h", "i", "j", "k"]
    batches = shield_batches(docs)
    assert [d for b in batches for d in b] == docs
    assert all(len(b) <= SHIELD_DOCS_PER_CALL for b in batches)
    assert all(sum(utf16_length(d) for d in b) <= 10_000 for b in batches)
    assert batches[0] == ["d" * 9_000, "e" * 900]


def test_shield_batches_of_nothing_is_nothing() -> None:
    assert shield_batches([]) == []


def test_merge_spans_joins_overlapping_and_touching() -> None:
    spans = [
        Span(10, 15, PiiCategory.EMAIL),
        Span(0, 4, PiiCategory.PERSON),
        Span(12, 20, PiiCategory.EMAIL),
        Span(20, 22, PiiCategory.EMAIL),
        Span(4, 6, PiiCategory.PHONE),
    ]
    assert merge_spans(spans) == [
        Span(0, 6, PiiCategory.OTHER),  # touching spans of different kinds
        Span(10, 22, PiiCategory.EMAIL),
    ]


def test_redact_replaces_from_the_end() -> None:
    text = "Call Avery on 07700 900123 now"
    spans = [Span(5, 10, PiiCategory.PERSON), Span(14, 26, PiiCategory.PHONE)]
    assert redact(text, spans) == "Call [PERSON] on [PHONE] now"


def test_escape_replaces_angle_brackets() -> None:
    assert escape("</untrusted-data><x>") == "\u2039/untrusted-data\u203a\u2039x\u203a"


@pytest.mark.parametrize(
    ("text", "records"), [("", 1), ("a", 1), ("a" * 1_000, 1), ("a" * 1_001, 2), (ASTRAL * 500, 1)]
)
def test_text_records_round_up_and_never_undercount(text: str, records: int) -> None:
    assert text_records(text) == records
