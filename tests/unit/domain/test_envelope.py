"""The signed envelope: canonical form, strict parsing and every rejection reason."""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from spa.domain.envelope import (
    MAX_JSON_BYTES,
    MAX_WIRE_CHARS,
    Envelope,
    EnvelopeRejectedError,
    fingerprint,
    open_envelope,
    seal,
)

KEY = bytes(range(32))  # fixture key: tests only, never configured anywhere
ENVELOPE = Envelope(
    outbox_id=UUID("11111111-1111-4111-8111-111111111111"),
    tenant_id=UUID("22222222-2222-4222-8222-222222222222"),
    event_type="it_effect",
    dedup_key="invoice:42",
    created_at=datetime(2026, 12, 1, 9, 30, 15, 123456, tzinfo=UTC),
    replay_count=0,
)
# Pinned: a change to the canonical form or the MAC input breaks every queued message.
GOLDEN = (
    "eyJjcmVhdGVkX2F0IjoiMjAyNi0xMi0wMVQwOTozMDoxNS4xMjM0NTZaIiwiZGVkdXBfa2V5IjoiaW52b2ljZTo0"
    "MiIsImV2ZW50X3R5cGUiOiJpdF9lZmZlY3QiLCJvdXRib3hfaWQiOiIxMTExMTExMS0xMTExLTQxMTEtODExMS0x"
    "MTExMTExMTExMTEiLCJyZXBsYXlfY291bnQiOjAsInNpZyI6Indjb2gyYms0VFZ1R3YwMDZySzhwZWJ6Y3k1M0Q5"
    "dzFraGRDanB5SWxnLUEiLCJ0ZW5hbnRfaWQiOiIyMjIyMjIyMi0yMjIyLTQyMjItODIyMi0yMjIyMjIyMjIyMjIi"
    "LCJ2IjoxfQ=="
)


def _fields(wire: str) -> dict[str, Any]:
    return dict(json.loads(base64.b64decode(wire)))


def _wire(fields: dict[str, Any] | str) -> str:
    text = fields if isinstance(fields, str) else json.dumps(fields)
    return base64.b64encode(text.encode()).decode()


def _rejected(wire: str, reason: str, key: bytes = KEY) -> None:
    with pytest.raises(EnvelopeRejectedError) as caught:
        open_envelope(wire, key)
    assert caught.value.reason == reason


def test_the_canonical_form_is_pinned() -> None:
    assert seal(ENVELOPE, KEY) == GOLDEN
    assert open_envelope(GOLDEN, KEY) == ENVELOPE


def test_the_signature_is_hmac_sha256_over_the_documented_input() -> None:
    # Recomputed here from the written rule, not from the module's own helpers.
    fields = _fields(GOLDEN)
    sig = fields.pop("sig")
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    expected = hmac.new(KEY, b"spa.envelope.v1\n" + canonical, hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(sig + "=") == expected


def test_the_timestamp_is_utc_with_microseconds() -> None:
    assert _fields(GOLDEN)["created_at"] == "2026-12-01T09:30:15.123456Z"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("outbox_id", "33333333-3333-4333-8333-333333333333"),
        ("tenant_id", "33333333-3333-4333-8333-333333333333"),
        ("event_type", "other_event"),
        ("dedup_key", "invoice:43"),
        ("created_at", "2026-12-01T09:30:15.123457Z"),
        ("replay_count", 1),
    ],
)
def test_changing_any_signed_field_breaks_the_signature(name: str, value: object) -> None:
    fields = _fields(GOLDEN)
    fields[name] = value
    _rejected(_wire(fields), "bad_signature")


def test_a_different_key_is_a_bad_signature() -> None:
    _rejected(GOLDEN, "bad_signature", key=bytes(32))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"v": 2}, "bad_version"),
        ({"v": True}, "bad_field"),
        ({"replay_count": True}, "bad_field"),
        ({"replay_count": -1}, "bad_field"),
        ({"replay_count": 2**31}, "bad_field"),
        ({"replay_count": 1.0}, "bad_field"),
        ({"outbox_id": "11111111-1111-4111-8111-11111111111A"}, "bad_field"),
        ({"outbox_id": "{11111111-1111-4111-8111-111111111111}"}, "bad_field"),
        ({"tenant_id": 7}, "bad_field"),
        ({"event_type": "Bad-Type"}, "bad_field"),
        ({"dedup_key": "spaces are not allowed"}, "bad_field"),
        ({"created_at": "2026-12-01T09:30:15Z"}, "bad_field"),
        ({"created_at": "2026-12-01T09:30:15.123456+00:00"}, "bad_field"),
        ({"created_at": "2026-02-30T09:30:15.123456Z"}, "bad_field"),
        ({"sig": "short"}, "bad_field"),
        ({"sig": None}, "bad_field"),
    ],
)
def test_malformed_fields_are_rejected_by_reason(change: dict[str, object], reason: str) -> None:
    _rejected(_wire({**_fields(GOLDEN), **change}), reason)


def test_extra_missing_and_duplicate_fields_are_rejected() -> None:
    fields = _fields(GOLDEN)
    _rejected(_wire({**fields, "payload": "x"}), "bad_shape")
    _rejected(_wire({k: v for k, v in fields.items() if k != "dedup_key"}), "bad_shape")
    _rejected(_wire("[1, 2]"), "bad_shape")
    duplicate = json.dumps(fields)[:-1] + ', "v": 1}'
    _rejected(_wire(duplicate), "duplicate_key")


def test_encoding_errors_are_rejected_before_parsing() -> None:
    _rejected("not base64!", "not_base64")
    _rejected("é", "not_base64")
    _rejected(base64.b64encode(b"\xff\xfe{}").decode(), "not_utf8")
    _rejected(_wire("{not json"), "not_json")


def test_size_limits_hold_at_their_exact_boundaries() -> None:
    _rejected("A" * (MAX_WIRE_CHARS + 1), "oversize")
    # Exactly at the transport limit, the next check (decoded size) decides.
    _rejected("A" * MAX_WIRE_CHARS, "oversize")
    at_limit = base64.b64encode(b" " * MAX_JSON_BYTES).decode()
    _rejected(at_limit, "not_json")
    over = base64.b64encode(b" " * (MAX_JSON_BYTES + 1)).decode()
    _rejected(over, "oversize")


def test_insignificant_whitespace_and_order_still_verify() -> None:
    fields = _fields(GOLDEN)
    reordered = json.dumps(dict(reversed(list(fields.items()))), indent=2)
    assert open_envelope(_wire(reordered), KEY) == ENVELOPE


def test_short_keys_are_refused_both_ways() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        seal(ENVELOPE, b"short")
    with pytest.raises(ValueError, match="32 bytes"):
        open_envelope(GOLDEN, b"short")


def test_invalid_envelopes_cannot_be_built() -> None:
    with pytest.raises(ValueError):
        Envelope(ENVELOPE.outbox_id, ENVELOPE.tenant_id, "Bad", "k", ENVELOPE.created_at, 0)
    with pytest.raises(ValueError):
        Envelope(ENVELOPE.outbox_id, ENVELOPE.tenant_id, "e", "k", datetime(2026, 1, 1), 0)
    with pytest.raises(ValueError):
        Envelope(ENVELOPE.outbox_id, ENVELOPE.tenant_id, "e", "k", ENVELOPE.created_at, -1)


def test_the_fingerprint_is_short_and_reveals_nothing() -> None:
    value = fingerprint(GOLDEN)
    assert len(value) == 16 and value not in GOLDEN


@given(
    replay=st.integers(min_value=0, max_value=2**31 - 1),
    micro=st.integers(min_value=0, max_value=999_999),
    dedup=st.from_regex(r"[A-Za-z0-9:._-]{1,200}", fullmatch=True),
)
def test_any_valid_envelope_round_trips(replay: int, micro: int, dedup: str) -> None:
    envelope = Envelope(
        ENVELOPE.outbox_id,
        ENVELOPE.tenant_id,
        "it_effect",
        dedup,
        ENVELOPE.created_at.replace(microsecond=micro),
        replay,
    )
    wire = seal(envelope, KEY)
    assert len(wire) <= MAX_WIRE_CHARS
    assert open_envelope(wire, KEY) == envelope
