"""Screening case review: read restricted cases and record a compliance decision.

Reads need ``screening.read`` and a decision ``screening.decide`` with a fresh sign-in;
only the compliance reviewer holds them, and only that role's transactions can see
SCREENING rows at all. A decision is Confirmed or False positive with a comment, on the
case version the person saw; it never changes a screening result, and a moved head
reopens the case for a new decision. Each decision row is its own record: screening
writes no audit events.

A decision carries an ``Idempotency-Key``: a retry of the same request returns the first
result, the same key for anything else is 409. Another tenant's case is 404.
"""

import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol
from uuid import UUID, uuid4

from spa.app.authz import HumanIdentity, Permission, require_fresh
from spa.app.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotDecidableError,
    NotFoundError,
    RetryLaterError,
    VersionConflictError,
)

if TYPE_CHECKING:
    from spa.app.identity import IdentityService

PAGE_MAX = 100
OFFSET_MAX = 10_000
HISTORY = 20
COMMENT_MAX = 2000
STATUSES = ("OPEN", "CONFIRMED", "FALSE_POSITIVE")


class ScreeningDecision(StrEnum):
    """A compliance reviewer's disposition of a screening case."""

    CONFIRMED = "CONFIRMED"
    FALSE_POSITIVE = "FALSE_POSITIVE"


@dataclass(frozen=True, slots=True)
class ScreeningCaseRow:
    """A case in the queue, as its head hit shows it.

    Attributes:
        id (UUID): The case.
        supplier_id (UUID): Its supplier.
        supplier (str | None): One of the supplier's published spellings.
        subject_kind (str): SUPPLIER, OFFICER or PSC.
        subject_form (str): The subject's name as screened.
        unique_id (str): The list entry's Unique ID.
        entry_kind (str): INDIVIDUAL, ENTITY or SHIP.
        regime (str): The entry's regime.
        result (str): STRONG or POSSIBLE.
        score (str): The name score, two places.
        status (str): OPEN, CONFIRMED or FALSE_POSITIVE.
        version (int): The evidence version a decision quotes.
        opened_at (datetime): When the case opened.
    """

    id: UUID
    supplier_id: UUID
    supplier: str | None
    subject_kind: str
    subject_form: str
    unique_id: str
    entry_kind: str
    regime: str
    result: str
    score: str
    status: str
    version: int
    opened_at: datetime


@dataclass(frozen=True, slots=True)
class HitRecord:
    """One hit: what matched, what agreed, and the list snapshot it came from.

    Attributes:
        id (UUID): The hit.
        result (str): STRONG or POSSIBLE.
        score (str): The name score, two places.
        subject_kind (str): SUPPLIER, OFFICER or PSC.
        subject_form (str): The subject's name as screened.
        matched_form (str): The list name it matched.
        agreed (tuple[tuple[str, str], ...]): Identifiers that agreed, as compared.
        relationship (str | None): An officer's role or a PSC's kind.
        control_band (tuple[str, ...]): A PSC's natures of control.
        source_date (date | None): Appointed or notified on.
        entry_kind (str): INDIVIDUAL, ENTITY or SHIP.
        regime (str): The entry's regime.
        designated_on (date | None): The entry's Date Designated, if published.
        generated_on (date): The list snapshot's date.
        load_sequence (int): The load attempt the run screened against.
        screened_at (datetime): When the run started.
    """

    id: UUID
    result: str
    score: str
    subject_kind: str
    subject_form: str
    matched_form: str
    agreed: tuple[tuple[str, str], ...]
    relationship: str | None
    control_band: tuple[str, ...]
    source_date: date | None
    entry_kind: str
    regime: str
    designated_on: date | None
    generated_on: date
    load_sequence: int
    screened_at: datetime


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """A recorded decision. Who decided stays in the restricted row, as a pseudonym.

    Attributes:
        id (UUID): The decision.
        decision (str): CONFIRMED or FALSE_POSITIVE.
        comment (str): The reviewer's comment.
        case_version (int): The evidence version decided.
        hit_id (UUID): The head hit at that version.
        actor_role (str): The deciding role.
        decided_at (datetime): When.
    """

    id: UUID
    decision: str
    comment: str
    case_version: int
    hit_id: UUID
    actor_role: str
    decided_at: datetime


@dataclass(frozen=True, slots=True)
class CheckRecord:
    """A check in the supplier's latest screening result.

    Attributes:
        check (str): DIRECT, IDENTITY or RELATED.
        state (str): COMPLETE, NOT_SCREENED or NOT_APPLICABLE.
        reason (str | None): Why not screened.
    """

    check: str
    state: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class ScreeningCaseDetail:
    """A case with its head hit, bounded history, payments and open checks.

    Attributes:
        case (ScreeningCaseRow): The case.
        head (HitRecord): The evidence a decision quotes.
        hits (tuple[HitRecord, ...]): The latest hits, newest first.
        hits_total (int): All of the case's hits.
        decisions (tuple[DecisionRecord, ...]): The latest decisions, newest first.
        decisions_total (int): All of them.
        paid_payments (int | None): Current payments on or after the designation; None
            when the entry is undated.
        paid_total (Decimal | None): Their sum.
        checks (tuple[CheckRecord, ...]): The supplier's latest result's checks.
        supplier_result (str | None): That result.
    """

    case: ScreeningCaseRow
    head: HitRecord
    hits: tuple[HitRecord, ...]
    hits_total: int
    decisions: tuple[DecisionRecord, ...]
    decisions_total: int
    paid_payments: int | None
    paid_total: Decimal | None
    checks: tuple[CheckRecord, ...]
    supplier_result: str | None


@dataclass(frozen=True, slots=True)
class ScreeningCasePage:
    """A page of the queue.

    Attributes:
        items (tuple[ScreeningCaseRow, ...]): Strong first, then by score.
        total (int): Cases matching the filter.
    """

    items: tuple[ScreeningCaseRow, ...]
    total: int


@dataclass(frozen=True, slots=True)
class LockedScreeningCase:
    """A case row locked for a decision.

    Attributes:
        status (str): Its status.
        version (int): Its version.
        head_hit_id (UUID): Its head hit.
    """

    status: str
    version: int
    head_hit_id: UUID


@dataclass(frozen=True, slots=True)
class ScreeningDecisionResult:
    """A recorded (or replayed) decision and the case after it.

    Attributes:
        decision (DecisionRecord): The decision.
        case (ScreeningCaseRow): The case now.
        replayed (bool): True when the key's earlier result was returned.
    """

    decision: DecisionRecord
    case: ScreeningCaseRow
    replayed: bool


class ScreeningCases(Protocol):
    """Screening reads and decision writes in the caller's authorized transaction."""

    async def list_cases(
        self, statuses: Sequence[str], limit: int, offset: int
    ) -> tuple[list[ScreeningCaseRow], int]:
        """A page of cases and the matching total."""

    async def detail(self, case_id: UUID, history: int) -> ScreeningCaseDetail | None:
        """One case; None when not visible."""

    async def lock(self, case_id: UUID) -> LockedScreeningCase | None:
        """The case row ``FOR UPDATE``; None when not visible."""

    async def now(self) -> datetime:
        """The database clock, now."""

    async def find_decision(self, pseudonym: str, key: UUID) -> tuple[UUID, UUID, str] | None:
        """A decision by the person's key: its id, case and request digest."""

    async def decision(self, decision_id: UUID) -> DecisionRecord | None:
        """One decision."""

    async def insert_decision(self, row: dict[str, object]) -> bool:
        """Insert the decision; False when the person's key was taken meanwhile."""

    async def set_status(self, case_id: UUID, status: str, version: int) -> int:
        """Set the decided status at that version; the number of rows changed."""


def decision_digest(
    case_id: UUID, decision: ScreeningDecision, expected_version: int, comment: str
) -> str:
    """Return the digest an idempotency key is bound to.

    Args:
        case_id (UUID): The case.
        decision (ScreeningDecision): The decision.
        expected_version (int): The quoted version.
        comment (str): The comment.

    Returns:
        str: SHA-256, hex, over the length-prefixed fields.
    """
    fields = ("screening-decide", str(case_id), decision.value, str(expected_version), comment)
    data = b"".join(len(f.encode()).to_bytes(4, "big") + f.encode() for f in fields)
    return hashlib.sha256(data).hexdigest()


class ScreeningCaseService:
    """Screening case reads and compliance decisions, for people."""

    def __init__(self, identity: "IdentityService") -> None:
        """Wire the port.

        Args:
            identity (IdentityService): Authorizes and opens the transaction.
        """
        self._identity = identity

    @asynccontextmanager
    async def _reading(self, token: str, tenant: str | None) -> AsyncIterator[ScreeningCases]:
        async with self._identity.authorize(token, tenant, Permission.SCREENING_READ) as request:
            yield request.transaction.screening()

    async def list_cases(
        self, token: str, tenant: str | None, status: Sequence[str] | None, limit: int, offset: int
    ) -> ScreeningCasePage:
        """Return a page of cases, Strong first, then by score.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (Sequence[str] | None): Statuses; OPEN when None.
            limit (int): 1 to 100.
            offset (int): Cases to skip.

        Returns:
            ScreeningCasePage: The page and the total.
        """
        if not 1 <= limit <= PAGE_MAX or not 0 <= offset <= OFFSET_MAX:
            raise InvalidRequestError("limit must be 1 to 100 and offset 0 to 10000")
        statuses = tuple(status or ("OPEN",))
        if any(s not in STATUSES for s in statuses):
            raise InvalidRequestError("unknown status")
        async with self._reading(token, tenant) as tx:
            rows, total = await tx.list_cases(statuses, limit, offset)
        return ScreeningCasePage(tuple(rows), total)

    async def detail(self, token: str, tenant: str | None, case_id: UUID) -> ScreeningCaseDetail:
        """Return one case with its evidence and history.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.

        Returns:
            ScreeningCaseDetail: The case.

        Raises:
            NotFoundError: No such case in this tenant.
        """
        async with self._reading(token, tenant) as tx:
            found = await tx.detail(case_id, HISTORY)
        if found is None:
            raise NotFoundError("no such case in this tenant")
        return found

    async def decide(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: ScreeningDecision,
        comment: str,
        expected_version: int,
        key: UUID,
    ) -> ScreeningDecisionResult:
        """Record a compliance decision on the version the person saw, once per key.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.
            decision (ScreeningDecision): Confirmed or False positive.
            comment (str): Required, up to 2,000 characters.
            expected_version (int): The version the person saw.
            key (UUID): The person's key for this request.

        Returns:
            ScreeningDecisionResult: The decision and the case after it.

        Raises:
            InvalidRequestError: An empty or too long comment.
            NotFoundError: No such case here.
            ForbiddenError: Not permitted, or not a person.
            StepUpRequiredError: No fresh sign-in at the database clock.
            IdempotencyConflictError: The key answered a different request.
            NotDecidableError: The case isn't OPEN.
            VersionConflictError: Another version.
            RetryLaterError: A lost race on the key; the same request is safe.
        """
        comment = comment.strip()
        if not comment or len(comment) > COMMENT_MAX:
            raise InvalidRequestError("a comment of 1 to 2,000 characters is required")
        digest = decision_digest(case_id, decision, expected_version, comment)
        for _ in (1, 2):
            result = await self._decide_once(
                token, tenant, case_id, decision, comment, expected_version, key, digest
            )
            if result is not None:
                return result
        raise RetryLaterError("idempotency key race")

    async def _decide_once(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: ScreeningDecision,
        comment: str,
        expected_version: int,
        key: UUID,
        digest: str,
    ) -> ScreeningDecisionResult | None:
        permission = Permission.SCREENING_DECIDE
        async with self._identity.authorize(token, tenant, permission) as request:
            principal = request.principal
            if not isinstance(principal.identity, HumanIdentity):
                raise ForbiddenError("decisions are for people")
            tx = request.transaction.screening()
            case = await tx.lock(case_id)
            if case is None:
                raise NotFoundError("no such case in this tenant")
            # Checked again after the lock wait, against the database clock.
            require_fresh(principal, await tx.now())
            stored = await tx.find_decision(principal.subject_pseudonym, key)
            if stored is not None:
                stored_id, stored_case, stored_digest = stored
                if (stored_case, stored_digest) != (case_id, digest):
                    raise IdempotencyConflictError("idempotency key reused")
                return await self._result(tx, stored_id, case_id, replayed=True)
            if case.status != "OPEN":
                raise NotDecidableError("not decidable")
            if case.version != expected_version:
                raise VersionConflictError("case changed")
            decision_id = uuid4()
            inserted = await tx.insert_decision(
                {
                    "t": principal.tenant_id, "id": decision_id, "c": case_id,
                    "v": case.version, "h": case.head_hit_id, "d": decision.value,
                    "comment": comment, "ps": principal.subject_pseudonym, "key": key,
                    "digest": digest,
                }
            )  # fmt: skip
            if not inserted:
                return None  # the key was taken meanwhile: the next attempt replays it
            if await tx.set_status(case_id, decision.value, case.version) != 1:
                raise VersionConflictError("case changed")
            return await self._result(tx, decision_id, case_id, replayed=False)

    async def _result(
        self, tx: ScreeningCases, decision_id: UUID, case_id: UUID, *, replayed: bool
    ) -> ScreeningDecisionResult:
        made = await tx.decision(decision_id)
        detail = await tx.detail(case_id, 1)
        assert made is not None and detail is not None  # noqa: S101 - locked and visible
        return ScreeningDecisionResult(made, detail.case, replayed)
