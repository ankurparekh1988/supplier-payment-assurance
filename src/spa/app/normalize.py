"""Normalization: one staged version becomes payments and rejections, all or nothing (FR-2).

Each staged record gets exactly one outcome, and the version moves to VERIFIED in the
same transaction, which the database lets commit only when the outcomes match the staged
records one to one. Normalization runs as its own transaction after staging, never
inside it, and once per version: a VERIFIED version is a no-op, and its raw rows are
deleted afterwards, so a later normalizer never re-reads it silently.

Logs carry counts, codes and identifiers only, never a field value or a fingerprint.
"""

import asyncio
import hashlib
import logging
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from spa.app.ingest import (
    CommitUnknownError,
    MaintenanceRequiredError,
    Record,
    TenantInactiveError,
)
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain.money import Money
from spa.domain.schemas import NormalizedPayment

logger = logging.getLogger(__name__)


class Code(StrEnum):
    """Why a staged record isn't a payment. The database CHECK matches."""

    WRONG_FIELD_COUNT = "WRONG_FIELD_COUNT"
    EMPTY_RECORD = "EMPTY_RECORD"
    MISSING_VALUE = "MISSING_VALUE"
    INVALID_FORMAT = "INVALID_FORMAT"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    INVALID_VALUE = "INVALID_VALUE"
    TOO_LONG = "TOO_LONG"


class Field(StrEnum):
    """The common-schema field a rejection names."""

    AMOUNT = "amount"
    PAYMENT_DATE = "payment_date"
    CARD_PAYMENT = "card_payment"
    IRRECOVERABLE_VAT = "irrecoverable_vat"
    SUPPLIER_NAME = "supplier_name"
    EXPENSE_TYPE = "expense_type"
    REFERENCE = "reference"
    SERVICE_AREA = "service_area"
    PURPOSE = "purpose"


class SupplierStatus(StrEnum):
    """Whether the publisher gave a beneficiary. Only NAMED can ever become a supplier."""

    NAMED = "NAMED"
    BLANK = "BLANK"
    REDACTED = "REDACTED"


@dataclass(frozen=True, slots=True)
class Accepted:
    """A staged record that is a payment.

    Attributes:
        record_number (int): Its logical record number in the version.
        line_number (int): The physical line it starts on.
        payment (NormalizedPayment): The payment in the common schema.
        supplier_status (SupplierStatus): Named, blank or redacted.
        irrecoverable_vat (Money | None): As published, if any.
        card_payment (bool | None): Whether it was card spend, where published.
        service_area (str | None): The publisher's service area; case context only.
        purpose (str | None): The publisher's purpose text; case context only.
    """

    record_number: int
    line_number: int
    payment: NormalizedPayment
    supplier_status: SupplierStatus
    irrecoverable_vat: Money | None = None
    card_payment: bool | None = None
    service_area: str | None = None
    purpose: str | None = None


@dataclass(frozen=True, slots=True)
class Rejected:
    """A staged record that isn't a payment, and why.

    Attributes:
        record_number (int): Its logical record number in the version.
        line_number (int): The physical line it starts on.
        code (Code): The first failure.
        field (Field | None): The field it concerns, for field-level codes.
    """

    record_number: int
    line_number: int
    code: Code
    field: Field | None = None


class MappingReviewRequiredError(Exception):
    """A beneficiary looks like a redaction but isn't a reviewed marker; nothing commits.

    Attributes:
        count (int): How many records carry such a value.
    """

    def __init__(self, count: int = 1) -> None:
        """Keep the count only; never the value.

        Args:
            count (int): How many records carry such a value.
        """
        super().__init__(f"{count} redaction-like beneficiaries need mapping review")
        self.count = count


class VersionNotFoundError(Exception):
    """No such version for the tenant."""


class VersionExpiredError(Exception):
    """The version's staging deadline has passed (by the database clock)."""


class VersionDeletedError(Exception):
    """The version's rows were deleted unverified; it can never be normalized."""


class StagingIncompleteError(Exception):
    """The staged rows aren't exactly records 1..N."""


class NoMappingError(Exception):
    """No mapping exists for the version's source."""


class SourceMapping(Protocol):
    """One source layout's mapping into the common schema."""

    source: str
    version: str

    def review_needed(self, records: Sequence[tuple[str, ...]]) -> int:
        """Count values that stop the version for mapping review."""
        ...

    def map(
        self,
        fields: tuple[str, ...],
        record_number: int,
        line_number: int,
        tenant_id: UUID,
        manifest_id: UUID,
    ) -> Accepted | Rejected:
        """Map one staged record to exactly one outcome."""
        ...


@dataclass(frozen=True, slots=True)
class Version:
    """The locked version being normalized.

    Attributes:
        tenant_id (UUID): The tenant.
        manifest_id (UUID): The version.
        source (str): Its source.
        period (date): Its month.
        sha256 (str): Its file's hash.
        rows_staged (int): How many records were staged.
    """

    tenant_id: UUID
    manifest_id: UUID
    source: str
    period: date
    sha256: str
    rows_staged: int


@dataclass(frozen=True, slots=True)
class Outcomes:
    """Every staged record's outcome.

    Attributes:
        normalizer (str): The mapping version that produced them.
        accepted (list[Accepted]): The payments.
        rejected (list[Rejected]): The rejections.
    """

    normalizer: str
    accepted: list[Accepted]
    rejected: list[Rejected]


@dataclass(frozen=True, slots=True)
class Verified:
    """A version's verification evidence as recorded.

    Attributes:
        rows_normalized (int): Payments.
        rows_rejected (int): Rejections.
        normalizer (str): The mapping version.
        already (bool): True if it was verified before this call.
    """

    rows_normalized: int
    rows_rejected: int
    normalizer: str
    already: bool = False


class VersionState(StrEnum):
    """Where a version stands, for reconciliation and reporting."""

    STAGED = "STAGED"
    VERIFIED = "VERIFIED"
    VERIFIED_DELETED = "VERIFIED_DELETED"
    EXPIRED_UNVERIFIED = "EXPIRED_UNVERIFIED"
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True, slots=True)
class Recorded:
    """A version's state as the database records it.

    Attributes:
        state (VersionState): Its state.
        verified (Verified | None): Its evidence, when verified.
    """

    state: VersionState
    verified: Verified | None = None


class Classifier(Protocol):
    """Classifies a locked version's records; the store calls it inside the transaction."""

    async def prepare(self, version: Version, records: Sequence[Record]) -> str:
        """Check everything that stops the whole version, once, with the locks held.

        Returns:
            str: The mapping version that will classify the records.
        """
        ...

    async def classify(self, version: Version, records: Sequence[Record]) -> Outcomes:
        """Give each record of one chunk exactly one outcome."""
        ...


class NormalizeStore(Protocol):
    """The worker's normalization transactions."""

    async def normalize(
        self, tenant_id: UUID, manifest_id: UUID, classifier: Classifier
    ) -> Verified:
        """Lock, read, classify, write and verify in one transaction."""
        ...

    async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
        """Re-read the version under its locks."""
        ...


class Outcome(StrEnum):
    """How one normalization ended."""

    NORMALIZED = "NORMALIZED"
    ALREADY_NORMALIZED = "ALREADY_NORMALIZED"
    EXPIRED = "EXPIRED"
    DELETED_UNVERIFIED = "DELETED_UNVERIFIED"
    INCOMPLETE_STAGING = "INCOMPLETE_STAGING"
    MAPPING_REVIEW_REQUIRED = "MAPPING_REVIEW_REQUIRED"
    NO_MAPPING = "NO_MAPPING"
    TENANT_INACTIVE = "TENANT_INACTIVE"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    NOT_FOUND = "NOT_FOUND"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    MAINTENANCE_REQUIRED = "MAINTENANCE_REQUIRED"


SUCCEEDED = frozenset({Outcome.NORMALIZED, Outcome.ALREADY_NORMALIZED})


@dataclass(frozen=True, slots=True)
class NormalizeResult:
    """How one normalization ended.

    Attributes:
        manifest_id (UUID): The version.
        outcome (Outcome): The outcome.
        rows_normalized (int | None): Payments, when known.
        rows_rejected (int | None): Rejections, when known.
        rejections (dict[str, int]): Counts per ``CODE`` or ``CODE:field``, this run only.
        seconds (float | None): Wall time of the transaction, when it ran.
    """

    manifest_id: UUID
    outcome: Outcome
    rows_normalized: int | None = None
    rows_rejected: int | None = None
    rejections: dict[str, int] = field(default_factory=dict)
    seconds: float | None = None

    @property
    def ok(self) -> bool:
        """Whether the version is normalized (now or before).

        Returns:
            bool: True on success.
        """
        return self.outcome in SUCCEEDED


def source_fingerprint(
    tenant_id: UUID, source: str, period: date, sha256: str, record_number: int
) -> str:
    """Return the exact source-row identity of a record: provenance, not content.

    Length-prefixed UTF-8 parts, so no two different tuples share an encoding. It
    identifies one record of one file; it is neither a content match across versions
    nor anonymization.

    Args:
        tenant_id (UUID): The tenant.
        source (str): The source key.
        period (date): The month.
        sha256 (str): The file's SHA-256.
        record_number (int): The logical record number.

    Returns:
        str: 64 lowercase hex characters.
    """
    digest = hashlib.sha256()
    for part in (str(tenant_id), source, period.isoformat(), sha256, str(record_number)):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    return digest.hexdigest()


def classify(mapping: SourceMapping, version: Version, records: Sequence[Record]) -> Outcomes:
    """Give every staged record exactly one outcome (pure).

    Args:
        mapping (SourceMapping): The source's mapping.
        version (Version): The version being normalized.
        records (Sequence[Record]): Every staged record, in order.

    Returns:
        Outcomes: The payments and rejections.

    Raises:
        MappingReviewRequiredError: A value needs mapping review; nothing is produced.
    """
    needs_review = mapping.review_needed([r.fields for r in records])
    if needs_review:
        raise MappingReviewRequiredError(needs_review)
    return classify_chunk(mapping, version, records)


def classify_chunk(mapping: SourceMapping, version: Version, records: Sequence[Record]) -> Outcomes:
    """Map one chunk of a version already cleared for review (pure).

    Args:
        mapping (SourceMapping): The source's mapping.
        version (Version): The version being normalized.
        records (Sequence[Record]): Consecutive staged records.

    Returns:
        Outcomes: Their payments and rejections.
    """
    accepted: list[Accepted] = []
    rejected: list[Rejected] = []
    for record in records:
        outcome = mapping.map(
            record.fields,
            record.record_number,
            record.line_number,
            version.tenant_id,
            version.manifest_id,
        )
        if isinstance(outcome, Accepted):
            accepted.append(outcome)
        else:
            rejected.append(outcome)
    return Outcomes(mapping.version, accepted, rejected)


def _tally(rejected: Sequence[Rejected]) -> dict[str, int]:
    counts = Counter(
        f"{r.code.value}:{r.field.value}" if r.field else r.code.value for r in rejected
    )
    return dict(sorted(counts.items()))


class _Classifier:
    """One run's classifier: the gate and review once, then chunks off the event loop."""

    def __init__(self, gate: Gate, mappings: Mapping[str, SourceMapping]) -> None:
        self._gate = gate
        self._mappings = mappings
        self._mapping: SourceMapping | None = None
        self.tally: Counter[str] = Counter()

    async def prepare(self, version: Version, records: Sequence[Record]) -> str:
        # The gate again, now the locks are held; then the whole-version review.
        await self._gate.check(Job.INGEST)
        mapping = self._mappings.get(version.source)
        if mapping is None:
            raise NoMappingError
        fields = [r.fields for r in records]
        needs_review = await asyncio.to_thread(mapping.review_needed, fields)
        if needs_review:
            raise MappingReviewRequiredError(needs_review)
        self._mapping = mapping
        return mapping.version

    async def classify(self, version: Version, records: Sequence[Record]) -> Outcomes:
        if self._mapping is None:
            raise RuntimeError("prepare first")
        outcomes = await asyncio.to_thread(classify_chunk, self._mapping, version, records)
        self.tally.update(_tally(outcomes.rejected))
        return outcomes


class Normalizer:
    """The normalization use case: one tenant, one version per call."""

    def __init__(
        self, store: NormalizeStore, gate: Gate, mappings: Mapping[str, SourceMapping]
    ) -> None:
        """Wire the ports.

        Args:
            store (NormalizeStore): The worker's database identity.
            gate (Gate): The window gate; normalization runs only when the window is OPEN.
            mappings (Mapping[str, SourceMapping]): Mappings by source key.
        """
        self._store = store
        self._gate = gate
        self._mappings = mappings

    async def run(self, tenant_id: UUID, manifest_id: UUID) -> NormalizeResult:
        """Normalize one staged version, or confirm it already is.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.

        Returns:
            NormalizeResult: How it ended; never raises for an expected refusal.
        """
        try:
            await self._gate.check(Job.INGEST)
        except WindowClosedError:
            return self._done(NormalizeResult(manifest_id, Outcome.WINDOW_CLOSED))
        classifier = _Classifier(self._gate, self._mappings)
        began = time.perf_counter()
        try:
            verified = await self._store.normalize(tenant_id, manifest_id, classifier)
        except CommitUnknownError:
            return await self._reconcile(tenant_id, manifest_id)
        except Exception as exc:
            return self._done(NormalizeResult(manifest_id, _refused(exc)))
        seconds = time.perf_counter() - began
        if verified.already:
            result = NormalizeResult(
                manifest_id,
                Outcome.ALREADY_NORMALIZED,
                verified.rows_normalized,
                verified.rows_rejected,
            )
        else:
            result = NormalizeResult(
                manifest_id,
                Outcome.NORMALIZED,
                verified.rows_normalized,
                verified.rows_rejected,
                dict(sorted(classifier.tally.items())),
                seconds,
            )
        return self._done(result)

    async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
        """Report where a version stands, without changing it.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.

        Returns:
            Recorded: Its state and any verification evidence.
        """
        return await self._store.recorded(tenant_id, manifest_id)

    async def _reconcile(self, tenant_id: UUID, manifest_id: UUID) -> NormalizeResult:
        # The commit's outcome was lost: the version's state, under its locks, decides.
        try:
            recorded = await self._store.recorded(tenant_id, manifest_id)
        except Exception:
            logger.warning("normalize.commit_unknown manifest=%s", manifest_id)
            return self._done(NormalizeResult(manifest_id, Outcome.UNKNOWN))
        if recorded.verified is not None:
            # This commit or a concurrent one: either way the version is normalized.
            evidence = recorded.verified
            return self._done(
                NormalizeResult(
                    manifest_id,
                    Outcome.NORMALIZED,
                    evidence.rows_normalized,
                    evidence.rows_rejected,
                )
            )
        outcome = {
            VersionState.STAGED: Outcome.FAILED,  # not committed: retry while in time
            VersionState.EXPIRED_UNVERIFIED: Outcome.DELETED_UNVERIFIED,
            VersionState.NOT_FOUND: Outcome.NOT_FOUND,
        }.get(recorded.state, Outcome.UNKNOWN)
        return self._done(NormalizeResult(manifest_id, outcome))

    @staticmethod
    def _done(result: NormalizeResult) -> NormalizeResult:
        # Counts, codes and identifiers only: never a value, name or fingerprint.
        logger.info(
            "normalize.finished manifest=%s outcome=%s normalized=%s rejected=%s codes=%s ms=%s",
            result.manifest_id,
            result.outcome.value,
            "-" if result.rows_normalized is None else result.rows_normalized,
            "-" if result.rows_rejected is None else result.rows_rejected,
            ",".join(f"{k}={v}" for k, v in result.rejections.items()) or "-",
            "-" if result.seconds is None else round(result.seconds * 1000),
        )
        return result


def _refused(exc: Exception) -> Outcome:
    mapped = {
        VersionNotFoundError: Outcome.NOT_FOUND,
        VersionExpiredError: Outcome.EXPIRED,
        VersionDeletedError: Outcome.DELETED_UNVERIFIED,
        StagingIncompleteError: Outcome.INCOMPLETE_STAGING,
        MappingReviewRequiredError: Outcome.MAPPING_REVIEW_REQUIRED,
        NoMappingError: Outcome.NO_MAPPING,
        TenantInactiveError: Outcome.TENANT_INACTIVE,
        WindowClosedError: Outcome.WINDOW_CLOSED,
    }
    if isinstance(exc, MaintenanceRequiredError):
        # Refused before its first write; the owner's maintenance of the stage clears it.
        logger.warning("normalize.maintenance_required relations=%s", ",".join(exc.relations))
        return Outcome.MAINTENANCE_REQUIRED
    for kind, outcome in mapped.items():
        if isinstance(exc, kind):
            if isinstance(exc, MappingReviewRequiredError):
                logger.warning("normalize.mapping_review count=%d", exc.count)
            return outcome
    # Rolled back before commit; only the class name is logged.
    logger.warning("normalize.failed error=%s", type(exc).__name__)
    return Outcome.FAILED
