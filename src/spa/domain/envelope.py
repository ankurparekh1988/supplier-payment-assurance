"""The signed queue envelope (contract 6): a wake-up that names one outbox row.

The envelope carries no payload. It names the row and its replay generation, and an
HMAC-SHA256 over a canonical form proves the platform wrote it. The worker still loads
the row and compares every field before acting: the row is the truth, the message only
says where to look.

Wire format: standard base64 of the envelope's UTF-8 JSON, the only encoding layer.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

VERSION: Final = 1
MAX_WIRE_CHARS: Final = 4096
"""Longest accepted message text, checked before decoding."""
MAX_JSON_BYTES: Final = 1024
"""Longest accepted decoded JSON."""
MAX_REPLAY_COUNT: Final = 2**31 - 1
"""The database column is a 32-bit integer."""

_DOMAIN: Final = b"spa.envelope.v1\n"
_FIELDS: Final = frozenset(
    {"v", "outbox_id", "tenant_id", "event_type", "dedup_key", "created_at", "replay_count", "sig"}
)
# The same grammars as the outbox CHECK constraints.
_EVENT_TYPE: Final = re.compile(r"[a-z][a-z0-9_]{0,62}")
_DEDUP_KEY: Final = re.compile(r"[A-Za-z0-9:._-]{1,200}")
_CREATED_AT: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SIG: Final = re.compile(r"[A-Za-z0-9_-]{43}")


class EnvelopeRejectedError(Exception):
    """The message isn't a valid envelope. ``reason`` is a fixed code, safe to log.

    Attributes:
        reason (str): One of a fixed set of codes; never message content.
    """

    def __init__(self, reason: str) -> None:
        """Keep the reason code.

        Args:
            reason (str): A fixed code such as ``bad_signature``.
        """
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Envelope:
    """The signed fields of one wake-up.

    Attributes:
        outbox_id (UUID): The outbox row.
        tenant_id (UUID): Its tenant.
        event_type (str): The handler to run.
        dedup_key (str): The row's dedup key, unique within the tenant.
        created_at (datetime): The row's creation time (UTC, microseconds).
        replay_count (int): The replay generation this wake-up is for.
    """

    outbox_id: UUID
    tenant_id: UUID
    event_type: str
    dedup_key: str
    created_at: datetime
    replay_count: int

    def __post_init__(self) -> None:
        """Refuse values the database would never hold.

        Raises:
            ValueError: If a field breaks its grammar or range.
        """
        if not _EVENT_TYPE.fullmatch(self.event_type):
            raise ValueError("event_type breaks its grammar")
        if not _DEDUP_KEY.fullmatch(self.dedup_key):
            raise ValueError("dedup_key breaks its grammar")
        if self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        if type(self.replay_count) is not int or not 0 <= self.replay_count <= MAX_REPLAY_COUNT:
            raise ValueError("replay_count out of range")

    def _fields(self) -> dict[str, Any]:
        return {
            "v": VERSION,
            "outbox_id": str(self.outbox_id),
            "tenant_id": str(self.tenant_id),
            "event_type": self.event_type,
            "dedup_key": self.dedup_key,
            "created_at": _format_time(self.created_at),
            "replay_count": self.replay_count,
        }


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical(fields: dict[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _mac(key: bytes, fields: dict[str, Any]) -> bytes:
    return hmac.new(key, _DOMAIN + _canonical(fields), hashlib.sha256).digest()


def _check_key(key: bytes) -> None:
    if len(key) < 32:
        raise ValueError("envelope key must be at least 32 bytes")


def seal(envelope: Envelope, key: bytes) -> str:
    """Sign an envelope and return the message text to send.

    Args:
        envelope (Envelope): The fields to sign.
        key (bytes): The envelope key, at least 32 bytes.

    Returns:
        str: Standard base64 of the signed JSON.
    """
    _check_key(key)
    fields = envelope._fields()
    sig = base64.urlsafe_b64encode(_mac(key, fields)).decode().rstrip("=")
    body = _canonical({**fields, "sig": sig})
    return base64.b64encode(body).decode()


def fingerprint(wire: str) -> str:
    """A short hash of a message, for logs instead of its content.

    Args:
        wire (str): The message text as received.

    Returns:
        str: The first 16 hex digits of its SHA-256.
    """
    return hashlib.sha256(wire.encode("utf-8", "replace")).hexdigest()[:16]


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise EnvelopeRejectedError("duplicate_key")
        result[name] = value
    return result


def _decode(wire: str) -> dict[str, Any]:
    if len(wire) > MAX_WIRE_CHARS:
        raise EnvelopeRejectedError("oversize")
    try:
        raw = base64.b64decode(wire.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise EnvelopeRejectedError("not_base64") from None
    if len(raw) > MAX_JSON_BYTES:
        raise EnvelopeRejectedError("oversize")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvelopeRejectedError("not_utf8") from None
    try:
        parsed = json.loads(text, object_pairs_hook=_no_duplicates)
    except EnvelopeRejectedError:
        raise
    except (ValueError, RecursionError):
        raise EnvelopeRejectedError("not_json") from None
    if not isinstance(parsed, dict) or set(parsed) != _FIELDS:
        raise EnvelopeRejectedError("bad_shape")
    return parsed


def _string(fields: dict[str, Any], name: str, pattern: re.Pattern[str]) -> str:
    value = fields[name]
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise EnvelopeRejectedError("bad_field")
    return value


def _integer(fields: dict[str, Any], name: str) -> int:
    value = fields[name]
    # bool is an int subclass; JSON true must never pass as 1.
    if type(value) is not int:
        raise EnvelopeRejectedError("bad_field")
    return value


def open_envelope(wire: str, key: bytes) -> Envelope:
    """Verify a message and return its envelope.

    Size, encoding, shape and every field are checked, then the signature over the
    canonical form. Nothing here touches tenant data.

    Args:
        wire (str): The message text as received.
        key (bytes): The envelope key.

    Returns:
        Envelope: The verified fields.

    Raises:
        EnvelopeRejectedError: With a fixed reason code.
    """
    _check_key(key)
    fields = _decode(wire)
    if _integer(fields, "v") != VERSION:
        raise EnvelopeRejectedError("bad_version")
    replay_count = _integer(fields, "replay_count")
    if not 0 <= replay_count <= MAX_REPLAY_COUNT:
        raise EnvelopeRejectedError("bad_field")
    outbox_id = UUID(_string(fields, "outbox_id", _UUID))
    tenant_id = UUID(_string(fields, "tenant_id", _UUID))
    event_type = _string(fields, "event_type", _EVENT_TYPE)
    dedup_key = _string(fields, "dedup_key", _DEDUP_KEY)
    created_text = _string(fields, "created_at", _CREATED_AT)
    try:
        created_at = datetime.strptime(created_text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        raise EnvelopeRejectedError("bad_field") from None
    sig = _string(fields, "sig", _SIG)
    try:
        given = base64.urlsafe_b64decode(sig + "=")
    except (binascii.Error, ValueError):
        raise EnvelopeRejectedError("bad_field") from None
    signed = {name: value for name, value in fields.items() if name != "sig"}
    if not hmac.compare_digest(given, _mac(key, signed)):
        raise EnvelopeRejectedError("bad_signature")
    return Envelope(outbox_id, tenant_id, event_type, dedup_key, created_at, replay_count)
