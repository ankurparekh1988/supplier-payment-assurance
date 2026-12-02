"""Structural validation: lossless decoding, strict CSV, the pinned header and bounds."""

import pytest

from spa.adapters.councils.leeds import HEADER
from spa.app import ingest
from spa.app.ingest import IngestFailedError, Reason, decode, parse
from tests.ingest_fixtures import MARKER, csv_bytes, row


def _reason(body: bytes) -> Reason:
    with pytest.raises(IngestFailedError) as caught:
        parse(body, HEADER)
    return caught.value.reason


def test_utf8_with_a_bom_is_utf8() -> None:
    text, encoding = decode(b"\xef\xbb\xbfa,b\r\n")
    assert (text, encoding) == ("a,b\r\n", "utf-8")


def test_windows_1252_only_when_utf8_fails() -> None:
    text, encoding = decode(b"O\x92Brien\r\n")  # 0x92: a right single quote in 1252
    assert (text, encoding) == ("O\N{RIGHT SINGLE QUOTATION MARK}Brien\r\n", "windows-1252")
    assert decode("O\N{RIGHT SINGLE QUOTATION MARK}Brien".encode())[1] == "utf-8"


def test_bytes_neither_encoding_accepts_are_refused_not_replaced() -> None:
    # 0x81 is invalid UTF-8 here and undefined in Windows-1252.
    assert _reason(b"\x81") is Reason.UNDECODABLE


def test_a_nul_byte_is_refused() -> None:
    assert _reason(csv_bytes([row(1)]) + b"\x00") is Reason.NUL_BYTE


def test_header_names_are_trimmed_and_both_fingerprints_kept() -> None:
    published = [*HEADER[:-2], "Beneficiary Name ", HEADER[-1]]
    trailing = parse(csv_bytes([row(1)], header=published), HEADER)
    exact = parse(csv_bytes([row(1)]), HEADER)
    assert trailing.header_fingerprint == exact.header_fingerprint
    assert trailing.raw_header_fingerprint != exact.raw_header_fingerprint


@pytest.mark.parametrize(
    "header",
    [
        HEADER[:-1],  # missing
        (*HEADER, "Extra"),  # extra
        (HEADER[1], HEADER[0], *HEADER[2:]),  # reordered
        ("",),  # empty
    ],
)
def test_any_other_header_is_schema_drift(header: tuple[str, ...]) -> None:
    assert _reason(csv_bytes([row(1)], header=header)) is Reason.SCHEMA_DRIFT


def test_an_empty_file_is_schema_drift() -> None:
    assert _reason(b"") is Reason.SCHEMA_DRIFT


def test_records_are_kept_exactly_as_published() -> None:
    published = [
        row(1, amount="-982.10"),  # a credit
        row(2, amount="358.50"),  # below 500
        row(3, beneficiary=""),  # blank
        row(4, beneficiary="REDACTED"),
        row(5, beneficiary=" Leading Space Ltd "),  # never trimmed here
        row(6, beneficiary='Comma, Quote "and"\r\nNew line'),  # quoted, multi-line
        ["only", "three", "fields"],  # wrong width: kept, not padded
        row(1, amount="1250.00"),  # a duplicate-looking record: kept
    ]
    parsed = parse(csv_bytes(published), HEADER)
    assert [list(r.fields) for r in parsed.records] == published
    assert [r.record_number for r in parsed.records] == list(range(1, 9))
    # The multi-line record spans two physical lines, so later records start one lower.
    assert [r.line_number for r in parsed.records] == [2, 3, 4, 5, 6, 7, 9, 10]


def test_a_blank_line_is_a_zero_width_record() -> None:
    body = csv_bytes([row(1)]) + b"\r\n" + csv_bytes([row(2)]).split(b"\r\n", 1)[1]
    parsed = parse(body, HEADER)
    assert [len(r.fields) for r in parsed.records] == [15, 0, 15]


def test_malformed_csv_fails_the_whole_file() -> None:
    body = csv_bytes([row(1)]) + b'a,"b"c,d\r\n'
    assert _reason(body) is Reason.MALFORMED_CSV


def test_too_many_fields_is_refused() -> None:
    assert _reason(csv_bytes([["x"] * 65])) is Reason.LIMIT_EXCEEDED


def test_a_field_too_long_is_refused() -> None:
    assert _reason(csv_bytes([row(1, beneficiary="x" * 2001)])) is Reason.LIMIT_EXCEEDED


def test_too_many_records_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "MAX_RECORDS", 3)
    assert len(parse(csv_bytes([row(n) for n in range(3)]), HEADER).records) == 3
    assert _reason(csv_bytes([row(n) for n in range(4)])) is Reason.LIMIT_EXCEEDED


def test_the_header_fingerprint_is_collision_safe() -> None:
    joined = ingest._fingerprint(["a,b"])
    split = ingest._fingerprint(["a", "b"])
    assert joined != split


def test_a_failure_never_carries_field_values() -> None:
    with pytest.raises(IngestFailedError) as caught:
        parse(csv_bytes([row(1, beneficiary=MARKER + "x" * 2001)]), HEADER)
    assert MARKER not in str(caught.value) and MARKER not in repr(caught.value)
