"""Anomaly cases (SPA-16): read them, and record a person's decision.

One case per flagged payment. Reads need ``case.read`` and a decision ``case.decide``
with a fresh sign-in; auditors get no case access yet, as for duplicate cases. A
decision quotes the version the person saw and carries an idempotency key; it is refused
unless the case's head run is current evidence in ``spa.anomaly_evidence_state()``.
Every decision moves the version by one, a budget-holder query included. Nothing is
recovered or sent automatically.
"""

import base64
import binascii
import hashlib
import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID, uuid4

from spa.app.authz import HumanIdentity, Permission, Principal, Role, require_fresh
from spa.app.cases import DuplicateKeyError, PostDissolution, StoredDecision
from spa.app.errors import (
    AuthError,
    ConflictError,
    EvidenceNotCurrentError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotDecidableError,
    NotFoundError,
    RetryLaterError,
    ServiceUnavailableError,
    VersionConflictError,
)
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain import anomalies as anom
from spa.domain import anomaly_cases as ac
from spa.domain import duplicates as dup

if TYPE_CHECKING:
    from spa.app.identity import IdentityService

PAGE_MAX: Final = 100
DEFAULT_STATUSES: Final = (ac.CaseStatus.REVIEW_REQUIRED.value,)
SEVERITY_RANK: Final = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
# A payment amount as stored: numeric(14,2), signed (credits are negative).
_PAYMENT_AMOUNT: Final = re.compile(r"-?[0-9]{1,12}\.[0-9]{2}")


@dataclass(frozen=True, slots=True)
class AnomalySummary:
    """An anomaly case on the queue.

    Attributes:
        id (UUID): The case.
        payment_id (UUID): Its payment.
        source (str): The payment's source.
        period (date): Its month.
        payment_date (date): When it was paid.
        supplier (str | None): The published supplier name; None when redacted.
        status (str): The review status.
        severity (str): The highest flag's severity.
        kinds (tuple[str, ...]): The flagged rules.
        amount (str): The payment amount, exact.
        exposure (str | None): Only for a payment after dissolution: its amount, or 0.00
            once a matched credit reverses it; None once superseded (no rule flags it now).
        credit_unresolved (bool): A contested, ambiguous or incomplete credit.
        evidence_current (bool): Its head run's evidence still holds.
        version (int): The version a decision quotes.
        card_payment (bool | None): Paid by procurement card, where the publisher says.
    """

    id: UUID
    payment_id: UUID
    source: str
    period: date
    payment_date: date
    supplier: str | None
    status: str
    severity: str
    kinds: tuple[str, ...]
    amount: str
    exposure: str | None
    credit_unresolved: bool
    evidence_current: bool
    version: int
    card_payment: bool | None = None


@dataclass(frozen=True, slots=True)
class HistoryPayment:
    """An earlier payment the history rules used for the case's payment.

    Attributes:
        payment_id (UUID): The payment.
        payment_date (date): When it was paid.
        amount (str): Exact.
        card_payment (bool | None): Paid by procurement card, where the publisher says.
    """

    payment_id: UUID
    payment_date: date
    amount: str
    card_payment: bool | None


@dataclass(frozen=True, slots=True)
class RuleView:
    """One rule's outcome for the case's payment in its head run.

    Attributes:
        kind (str): The rule.
        verdict (str): Flagged, clear, gap or not applicable.
        gap (str | None): Why it couldn't be decided.
        evidence (dict[str, str]): What the rule read: the history and its as-of month,
            credit candidates, or the company facts with the check and link method.
    """

    kind: str
    verdict: str
    gap: str | None
    evidence: dict[str, str]


@dataclass(frozen=True, slots=True)
class AnomalyDecisionView:
    """A recorded decision (who decided is in the audit log).

    Attributes:
        id (UUID): The decision.
        decision (str): Its code.
        final (bool): Whether it decided the case.
        case_version (int): The version it was made on.
        actor_role (str): The decider's role.
        decided_at (str): When.
    """

    id: UUID
    decision: str
    final: bool
    case_version: int
    actor_role: str
    decided_at: str


@dataclass(frozen=True, slots=True)
class AnomalyDetail:
    """A case with its rule outcomes and its latest 20 decisions.

    Attributes:
        case (AnomalySummary): The case.
        head_run_id (UUID): The run its evidence comes from.
        reversal (str | None): The payment's reversal status.
        credit_id (UUID | None): The matched credit.
        rules (tuple[RuleView, ...]): All four rules, flagged or not; empty once superseded.
        decisions (tuple[AnomalyDecisionView, ...]): Newest first.
        history (tuple[HistoryPayment, ...]): The earlier payments both history rules
            used, as published by the as-of month, in canonical order; empty without one.
    """

    case: AnomalySummary
    head_run_id: UUID
    reversal: str | None
    credit_id: UUID | None
    rules: tuple[RuleView, ...]
    decisions: tuple[AnomalyDecisionView, ...]
    history: tuple[HistoryPayment, ...] = ()


@dataclass(frozen=True, slots=True)
class AnomalyPage:
    """A page of cases, highest severity and amount first.

    Attributes:
        items (tuple[AnomalySummary, ...]): The cases.
        next_cursor (str | None): The next page's cursor.
        gaps (dict[str, int]): Rows not evaluated, by ``KIND.REASON``, summed over each
            target's latest run; whatever the filters.
    """

    items: tuple[AnomalySummary, ...]
    next_cursor: str | None
    gaps: dict[str, int]


@dataclass(frozen=True, slots=True)
class LockedAnomaly:
    """A case row locked for a decision.

    Attributes:
        id (UUID): The case.
        status (str): Its status.
        version (int): Its version.
        head_run_id (UUID): Its head run.
        digest (str): Its evidence digest.
    """

    id: UUID
    status: str
    version: int
    head_run_id: UUID
    digest: str


@dataclass(frozen=True, slots=True)
class AnomalyDecisionResult:
    """A recorded (or replayed) decision and the case after it.

    Attributes:
        decision_id (UUID): The decision.
        decision (str): Its code.
        final (bool): Whether it decided the case.
        case (AnomalySummary): The case now.
        replayed (bool): True when the key's earlier result was returned.
    """

    decision_id: UUID
    decision: str
    final: bool
    case: AnomalySummary
    replayed: bool


Position = tuple[int, str, str]
"""A keyset position: severity rank, amount and case id."""


class AnomalyTransaction(Protocol):
    """Anomaly case reads and decision writes in the caller's authorized transaction."""

    async def post_dissolution(self) -> PostDissolution:
        """The separate post-dissolution figure (one statement)."""

    async def list_cases(
        self, status: Sequence[str], kind: str | None, severity: str | None, limit: int,
        after: Position | None,
    ) -> list[AnomalySummary]:  # fmt: skip
        """A page of cases (one statement)."""

    async def gap_counts(self) -> dict[str, int]:
        """Rows not evaluated by ``KIND.REASON``, over each target's latest run."""

    async def detail(self, case_id: UUID) -> AnomalyDetail | None:
        """One case with its outcomes and decisions (one statement)."""

    async def lock_case(self, case_id: UUID) -> LockedAnomaly | None:
        """The case row ``FOR UPDATE``."""

    async def now(self) -> datetime:
        """The database clock, now."""

    async def find_decision(self, directory: UUID, oid: UUID, key: UUID) -> StoredDecision | None:
        """A decision by the person's idempotency key."""

    async def head_current(self, head_run_id: UUID) -> bool:
        """Whether the run is current evidence."""

    async def insert_decision(self, row: dict[str, object]) -> None:
        """Insert the decision.

        Raises:
            DuplicateKeyError: The idempotency key was taken meanwhile.
        """

    async def transition(self, case_id: UUID, status: str, expected_version: int) -> int:
        """Move the case one version on; the number of rows changed."""

    async def decision(self, decision_id: UUID) -> tuple[str, bool] | None:
        """A decision's code and finality."""

    async def audit(
        self, tenant_id: UUID, pseudonym: str, action: str, case_id: UUID, reason: str,
        before: str | None, after: str | None, outcome: str = "SUCCEEDED",
    ) -> None:  # fmt: skip
        """Append the person's action (or refusal) to the audit log."""


def request_digest(case_id: UUID, decision: str, expected_version: int) -> str:
    """Return the digest an idempotency key is bound to.

    Args:
        case_id (UUID): The case.
        decision (str): The code.
        expected_version (int): The quoted version.

    Returns:
        str: SHA-256, hex, over the length-prefixed fields.
    """
    fields = ("anomaly-decide", str(case_id), decision, str(expected_version))
    return hashlib.sha256(b"".join(dup.field_bytes(f) for f in fields)).hexdigest()


def encode_cursor(case: AnomalySummary) -> str:
    """Return the cursor after this case.

    Args:
        case (AnomalySummary): The last case of a page.

    Returns:
        str: base64url of its position.
    """
    values = [SEVERITY_RANK[case.severity], case.amount, str(case.id)]
    raw = json.dumps([str(v) for v in values], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> Position:
    """Return a cursor's checked position.

    Args:
        cursor (str): A cursor this service issued.

    Returns:
        Position: Rank, exact amount and case id.

    Raises:
        InvalidRequestError: Not one of ours.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if not isinstance(values, list) or len(values) != 3:
            raise ValueError
        rank, amount, case_id = (str(v) for v in values)
        if not _PAYMENT_AMOUNT.fullmatch(amount):  # as text: no exponent is ever expanded
            raise ValueError
        position = (int(rank), amount, str(UUID(case_id)))
    except (ValueError, binascii.Error):
        raise InvalidRequestError("invalid cursor") from None
    if position[0] not in SEVERITY_RANK.values():
        raise InvalidRequestError("invalid cursor")
    return position


class AnomalyCaseService:
    """Anomaly case reads and human decisions, for people (never auditors yet)."""

    def __init__(self, identity: "IdentityService", gate: Gate) -> None:
        """Wire the ports.

        Args:
            identity (IdentityService): Authorizes and opens the transaction.
            gate (Gate): The startup gate; decisions wait for an OPEN window.
        """
        self._identity = identity
        self._gate = gate

    @asynccontextmanager
    async def _reading(self, token: str, tenant: str | None) -> AsyncIterator[AnomalyTransaction]:
        async with self._identity.authorize(token, tenant, Permission.CASE_READ) as request:
            _refuse_auditors(request.principal)
            yield request.transaction.anomalies()

    async def list_cases(
        self,
        token: str,
        tenant: str | None,
        status: Sequence[str] | None,
        kind: str | None,
        severity: str | None,
        cursor: str | None,
        limit: int,
    ) -> AnomalyPage:
        """Return a page of cases, highest severity and amount first.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (Sequence[str] | None): Statuses; open ones when None.
            kind (str | None): Only cases flagged by this rule.
            severity (str | None): A severity filter.
            cursor (str | None): The previous page's cursor.
            limit (int): 1 to 100.

        Returns:
            AnomalyPage: The page.
        """
        if not 1 <= limit <= PAGE_MAX:
            raise InvalidRequestError("limit must be 1 to 100")
        if kind is not None and kind not in {k.value for k in anom.Kind}:
            raise InvalidRequestError("unknown kind")
        after = decode_cursor(cursor) if cursor is not None else None
        async with self._reading(token, tenant) as tx:
            rows = await tx.list_cases(
                tuple(status or DEFAULT_STATUSES), kind, severity, limit + 1, after
            )
            gaps = await tx.gap_counts()
        page = rows[:limit]
        cursor_out = encode_cursor(page[-1]) if len(rows) > limit else None
        return AnomalyPage(tuple(page), cursor_out, gaps)

    async def detail(self, token: str, tenant: str | None, case_id: UUID) -> AnomalyDetail:
        """Return one case with its rule outcomes and decisions.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.

        Returns:
            AnomalyDetail: The case.

        Raises:
            NotFoundError: No such case in this tenant.
        """
        async with self._reading(token, tenant) as tx:
            found = await tx.detail(case_id)
        if found is None:
            raise NotFoundError("no such case in this tenant")
        return found

    async def decide(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: ac.Decision,
        expected_version: int,
        key: UUID,
    ) -> AnomalyDecisionResult:
        """Record a person's decision on a case, exactly once per key.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.
            decision (ac.Decision): The code.
            expected_version (int): The version the person saw.
            key (UUID): The person's idempotency key for this request.

        Returns:
            AnomalyDecisionResult: The decision and the case after it.

        Raises:
            NotFoundError: No such case here.
            ForbiddenError: Not permitted, or an auditor.
            StepUpRequiredError: No fresh sign-in at the database clock.
            IdempotencyConflictError: The key answered a different request.
            EvidenceNotCurrentError: The head run isn't current evidence.
            NotDecidableError: The case isn't ``REVIEW_REQUIRED``.
            VersionConflictError: Another version.
            RetryLaterError: A lost race or an unknown commit; the same request is safe.
        """
        try:
            await self._gate.check(Job.REPLAY)
        except WindowClosedError as exc:
            raise ServiceUnavailableError(str(exc)) from None
        digest = request_digest(case_id, decision.value, expected_version)
        for attempt in (1, 2):
            try:
                return await self._decide_once(
                    token, tenant, case_id, decision, expected_version, key, digest
                )
            except DuplicateKeyError:
                if attempt == 2:
                    raise RetryLaterError("idempotency key race") from None
            except ConflictError as exc:
                await self._refused(token, tenant, case_id, exc.code)
                raise
            except _CommitUnknownError:
                return await self._readback(token, tenant, case_id, key, digest)
        raise RetryLaterError("unreachable")  # pragma: no cover

    async def _decide_once(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: ac.Decision,
        expected_version: int,
        key: UUID,
        digest: str,
    ) -> AnomalyDecisionResult:
        committing = False
        try:
            async with self._identity.authorize(token, tenant, Permission.CASE_DECIDE) as request:
                principal = request.principal
                _refuse_auditors(principal)
                person = principal.identity
                if not isinstance(person, HumanIdentity):
                    raise ForbiddenError("decisions are for people")
                tx = request.transaction.anomalies()
                case = await tx.lock_case(case_id)
                if case is None:
                    raise NotFoundError("no such case in this tenant")
                # Checked again after the lock wait, against the database clock.
                require_fresh(principal, await tx.now())
                stored = await tx.find_decision(person.tid, person.oid, key)
                if stored is not None:
                    if (stored.case_id, stored.request_digest) != (case_id, digest):
                        raise IdempotencyConflictError("idempotency key reused")
                    return await self._result(tx, stored.id, case_id, replayed=True)
                if not await tx.head_current(case.head_run_id):
                    raise EvidenceNotCurrentError("evidence not current")
                if case.status != ac.CaseStatus.REVIEW_REQUIRED:
                    raise NotDecidableError("not decidable")
                if case.version != expected_version:
                    raise VersionConflictError("case changed")
                after = ac.DECISION_STATUS[decision]
                decision_id = uuid4()
                await tx.insert_decision(
                    {
                        "t": principal.tenant_id, "id": decision_id, "c": case_id,
                        "v": case.version, "r": case.head_run_id, "dg": case.digest,
                        "d": decision.value, "tid": person.tid, "oid": person.oid,
                        "ps": principal.subject_pseudonym, "fp": anom.fingerprint(),
                        "key": key, "digest": digest,
                    }
                )  # fmt: skip
                status = (after or ac.CaseStatus.REVIEW_REQUIRED).value
                if await tx.transition(case_id, status, case.version) != 1:
                    raise VersionConflictError("case changed")
                await tx.audit(
                    principal.tenant_id, principal.subject_pseudonym,
                    "case.decided" if after else "case.queried", case_id,
                    decision.value.lower(), case.status, status,
                )  # fmt: skip
                result = await self._result(tx, decision_id, case_id, replayed=False)
                committing = True  # leaving the block commits
            return result
        except (AuthError, DuplicateKeyError):
            raise
        except Exception as exc:
            if committing:
                raise _CommitUnknownError from exc
            raise

    async def _refused(self, token: str, tenant: str | None, case_id: UUID, code: str) -> None:
        # A 409 is audited in its own short transaction; the refused one rolled back.
        async with self._identity.authorize(token, tenant, Permission.CASE_READ) as request:
            principal = request.principal
            await request.transaction.anomalies().audit(
                principal.tenant_id, principal.subject_pseudonym, "case.decision_refused",
                case_id, code, None, None, outcome="REFUSED",
            )  # fmt: skip

    async def _result(
        self, tx: AnomalyTransaction, decision_id: UUID, case_id: UUID, *, replayed: bool
    ) -> AnomalyDecisionResult:
        detail = await tx.detail(case_id)
        made = await tx.decision(decision_id)
        assert detail is not None and made is not None  # noqa: S101 - locked and visible
        code, final = made
        return AnomalyDecisionResult(decision_id, code, final, detail.case, replayed)

    async def _readback(
        self, token: str, tenant: str | None, case_id: UUID, key: UUID, digest: str
    ) -> AnomalyDecisionResult:
        # One bounded readback after an unknown commit; never a second attempt.
        async with self._identity.authorize(token, tenant, Permission.CASE_DECIDE) as request:
            person = request.principal.identity
            assert isinstance(person, HumanIdentity)  # noqa: S101 - checked before the commit
            tx = request.transaction.anomalies()
            stored = await tx.find_decision(person.tid, person.oid, key)
            if stored is None or (stored.case_id, stored.request_digest) != (case_id, digest):
                raise RetryLaterError("outcome unknown")
            return await self._result(tx, stored.id, case_id, replayed=True)


class _CommitUnknownError(Exception):
    """The decision's commit began and failed; its outcome is unknown."""


def _refuse_auditors(principal: Principal) -> None:
    # As for duplicate cases: no case access for auditors yet.
    if principal.engagement is not None or Role.AUDITOR in principal.roles:
        raise ForbiddenError("auditor case access is not available yet")
