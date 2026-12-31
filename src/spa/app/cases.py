"""Duplicate review cases (FR-6, FR-12): the build job.

A build reads the tenant's complete target set and every pinned current run, computes
one immutable plan (``spa.domain.case_plan``), then publishes it: a start transaction
re-checks everything the plan was computed on, under the tenant's exclusive case lock;
each batch writes exactly its planned items; the seal recomputes and checks the whole
build. Nothing replans after the start, nothing resumes after a failure: a later run
starts a new generation that reconciles from the actual state.

Every refusal is a distinct outcome and nothing is retried. A lost commit is read back
once. Logs carry counts and identifiers only.
"""

import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol
from uuid import UUID, uuid4

from spa.app.authz import HumanIdentity, Permission, Principal, Role, require_fresh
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
from spa.app.ingest import CommitUnknownError, MaintenanceRequiredError, TenantInactiveError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain import case_plan as cp
from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.case_plan import CaseCapError, CaseCaps, TargetIdentity
from spa.domain.cases import CaseInvariantError, FlagIn, PaymentIn, RunIn
from spa.domain.screening import CompanyDates, date_status
from spa.domain.sources import source_name
from spa.domain.states import CaseState

if TYPE_CHECKING:
    from spa.app.identity import IdentityService

logger = logging.getLogger(__name__)


class BuildOutcome(StrEnum):
    """How a build ended."""

    SEALED = "SEALED"
    ALREADY_BUILT = "ALREADY_BUILT"
    BUILD_IN_PROGRESS = "BUILD_IN_PROGRESS"
    PLAN_STALE = "PLAN_STALE"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    SUPERSEDED_BUILD = "SUPERSEDED_BUILD"
    DEADLINE = "DEADLINE"
    CAP_EXCEEDED = "CAP_EXCEEDED"
    INVARIANT_FAILED = "INVARIANT_FAILED"
    COMMIT_UNKNOWN = "COMMIT_UNKNOWN"
    TENANT_INACTIVE = "TENANT_INACTIVE"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    MAINTENANCE_REQUIRED = "MAINTENANCE_REQUIRED"


class PlanStaleError(Exception):
    """The case state or newest build changed since the plan was computed."""


class SourceChangedError(Exception):
    """The tenant's target set changed since it was pinned."""


class BuildInProgressError(Exception):
    """The newest build is unsealed and still within its deadline."""


class BuildFencedError(Exception):
    """This build may no longer write: ``SUPERSEDED_BUILD`` or ``DEADLINE``.

    Attributes:
        reason (str): Which fence.
    """

    def __init__(self, reason: str) -> None:
        """Create the error.

        Args:
            reason (str): ``SUPERSEDED_BUILD`` or ``DEADLINE``.
        """
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class HeadBuild:
    """The tenant's newest build.

    Attributes:
        build_id (UUID): The build.
        generation (int): Its generation.
        sealed (bool): Whether it is sealed.
        in_progress (bool): Unsealed and within its publication deadline.
        target_digest (str): The target set it pinned.
    """

    build_id: UUID
    generation: int
    sealed: bool
    in_progress: bool
    target_digest: str


@dataclass(frozen=True, slots=True)
class BuildStart:
    """Everything the start transaction re-checks and writes.

    Attributes:
        build_id (UUID): The new build.
        generation (int): Its generation.
        head_generation (int): The newest generation the plan was computed against (0:
            none).
        targets (tuple[TargetIdentity, ...]): The pinned target set.
        target_digest (str): Its digest.
        case_state_digest (str): The pinned open-case state.
        plan (cp.BuildPlan): The plan.
        aggregate (cp.Aggregate): The tenant aggregate the seal records.
        publish_seconds (int): The publication deadline.
    """

    build_id: UUID
    generation: int
    head_generation: int
    targets: tuple[TargetIdentity, ...]
    target_digest: str
    case_state_digest: str
    plan: cp.BuildPlan
    aggregate: cp.Aggregate
    publish_seconds: int


@dataclass(frozen=True, slots=True)
class BuildResult:
    """A build's outcome.

    Attributes:
        outcome (BuildOutcome): How it ended.
        reason (str | None): The cap or invariant code, or the relations needing
            maintenance, when there is one.
        build_id (UUID | None): The build, once started.
        generation (int | None): Its generation, once started.
        counts (dict[str, int]): The plan's totals, once computed.
    """

    outcome: BuildOutcome
    reason: str | None = None
    build_id: UUID | None = None
    generation: int | None = None
    counts: dict[str, int] = field(default_factory=dict)


def _named(exc: MaintenanceRequiredError) -> str:
    return ",".join(exc.relations)


class CaseStore(Protocol):
    """The worker's case-build reads and transactions."""

    async def targets(self, tenant_id: UUID, limit: int) -> list[TargetIdentity]:
        """Every month of the tenant, at most ``limit + 1`` (a sentinel)."""

    async def head(self, tenant_id: UUID) -> HeadBuild | None:
        """The newest build, if any."""

    async def runs(
        self, tenant_id: UUID, run_ids: Sequence[UUID]
    ) -> tuple[list[RunIn], list[FlagIn]]:
        """Each pinned run's snapshot, stored reversal rows and flags."""

    async def payments(self, tenant_id: UUID, ids: Sequence[UUID]) -> dict[UUID, PaymentIn]:
        """Member payments by id."""

    async def credit_owners(
        self, tenant_id: UUID, run_ids: Sequence[UUID], credit_ids: Sequence[UUID]
    ) -> dict[UUID, set[UUID]]:
        """Every payment each credit is ``MATCHED`` to, across the pinned runs."""

    async def open_cases(self, tenant_id: UUID, limit: int) -> list[cp.OpenCase]:
        """Every non-terminal case, at most ``limit + 1``."""

    async def decided(
        self, tenant_id: UUID, payment_ids: Sequence[UUID], per_payment_limit: int
    ) -> list[cp.DecidedRevision]:
        """Decided revisions holding any of the payments.

        Raises:
            CaseCapError: ``LINEAGE_LIMIT`` beyond the per-payment limit.
        """

    async def start(self, tenant_id: UUID, start: BuildStart) -> None:
        """Re-check the pins under the exclusive case lock and write the build and plan.

        Raises:
            PlanStaleError: The head or case state changed.
            SourceChangedError: The target set changed.
            BuildInProgressError: Another build is in progress.
        """

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        """Write one planned batch and its receipt.

        Raises:
            BuildFencedError: The build may no longer write.
            SourceChangedError: The target set changed.
            PlanStaleError: A planned case isn't in its pinned state.
            CommitUnknownError: The commit outcome is unknown.
        """

    async def seal(
        self, tenant_id: UUID, build_id: UUID, *, aggregate: cp.Aggregate, gap_targets: int
    ) -> None:
        """Seal the build; the database proves it and writes its audit event."""

    async def receipted_batches(self, tenant_id: UUID, build_id: UUID) -> set[int]:
        """The batch numbers with a committed receipt."""


class CaseBuilder:
    """Builds and publishes the tenant's duplicate cases."""

    def __init__(
        self,
        store: CaseStore,
        gate: Gate,
        caps: CaseCaps | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Wire the ports.

        Args:
            store (CaseStore): The worker's store.
            gate (Gate): The startup gate; a build waits for an OPEN window.
            caps (CaseCaps | None): The limits; the provisional defaults when None.
            clock (Callable[[], float]): Monotonic seconds, for the compute budget.
        """
        self._store = store
        self._gate = gate
        self._caps = caps or CaseCaps()
        self._clock = clock

    async def run(self, tenant_id: UUID) -> BuildResult:
        """Build the tenant's cases once.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            BuildResult: The outcome; only ``SEALED`` and ``ALREADY_BUILT`` succeed.
        """
        try:
            await self._gate.check(Job.INGEST)
            result = await self._run(tenant_id)
        except WindowClosedError:
            result = BuildResult(BuildOutcome.WINDOW_CLOSED)
        except TenantInactiveError:
            result = BuildResult(BuildOutcome.TENANT_INACTIVE)
        logger.info(
            "cases.build tenant=%s outcome=%s reason=%s generation=%s counts=%s",
            tenant_id, result.outcome.value, result.reason, result.generation, result.counts,
        )  # fmt: skip
        return result

    async def _run(self, tenant_id: UUID) -> BuildResult:
        began = self._clock()
        caps = self._caps
        targets = await self._store.targets(tenant_id, caps.targets)
        if len(targets) > caps.targets:
            return BuildResult(BuildOutcome.CAP_EXCEEDED, "TARGETS")
        digest = cp.target_digest(targets)
        head = await self._store.head(tenant_id)
        if head is not None and head.sealed and head.target_digest == digest:
            return BuildResult(BuildOutcome.ALREADY_BUILT, generation=head.generation)
        if head is not None and not head.sealed and head.in_progress:
            return BuildResult(BuildOutcome.BUILD_IN_PROGRESS, generation=head.generation)
        generation = (head.generation if head else 0) + 1
        try:
            start = await self._plan(tenant_id, targets, digest, generation, head)
        except CaseCapError as exc:
            return BuildResult(BuildOutcome.CAP_EXCEEDED, exc.reason)
        except CaseInvariantError as exc:
            logger.error("cases.invariant tenant=%s reason=%s", tenant_id, exc.reason)
            return BuildResult(BuildOutcome.INVARIANT_FAILED, exc.reason)
        counts = dict(start.plan.totals)
        if self._clock() - began > caps.compute_seconds:
            return BuildResult(BuildOutcome.DEADLINE, "COMPUTE", counts=counts)
        try:
            await self._store.start(tenant_id, start)
        except PlanStaleError:
            return BuildResult(BuildOutcome.PLAN_STALE, counts=counts)
        except SourceChangedError:
            return BuildResult(BuildOutcome.SOURCE_CHANGED, counts=counts)
        except BuildInProgressError:
            return BuildResult(BuildOutcome.BUILD_IN_PROGRESS, counts=counts)
        except MaintenanceRequiredError as exc:
            return BuildResult(BuildOutcome.MAINTENANCE_REQUIRED, _named(exc), counts=counts)
        done = BuildResult(BuildOutcome.SEALED, None, start.build_id, generation, counts)
        return await self._publish(tenant_id, start, done)

    async def _publish(self, tenant_id: UUID, start: BuildStart, done: BuildResult) -> BuildResult:
        build_id = start.build_id

        def stopped(outcome: BuildOutcome, reason: str | None = None) -> BuildResult:
            return BuildResult(outcome, reason, build_id, done.generation, done.counts)

        for batch in start.plan.batches:
            try:
                await self._store.publish(tenant_id, build_id, batch)
            except BuildFencedError as exc:
                return stopped(BuildOutcome(exc.reason))
            except SourceChangedError:
                return stopped(BuildOutcome.SOURCE_CHANGED)
            except PlanStaleError:
                return stopped(BuildOutcome.PLAN_STALE)
            except MaintenanceRequiredError as exc:
                # Earlier batches stay committed; the build stays open and unsealed.
                return stopped(BuildOutcome.MAINTENANCE_REQUIRED, _named(exc))
            except CommitUnknownError:
                if batch.batch_no not in await self._store.receipted_batches(tenant_id, build_id):
                    return stopped(BuildOutcome.COMMIT_UNKNOWN)
        gaps = sum(1 for t in start.targets if t.run_id is None)
        try:
            await self._store.seal(tenant_id, build_id, aggregate=start.aggregate, gap_targets=gaps)
        except BuildFencedError as exc:
            return stopped(BuildOutcome(exc.reason))
        except SourceChangedError:
            return stopped(BuildOutcome.SOURCE_CHANGED)
        except MaintenanceRequiredError as exc:
            return stopped(BuildOutcome.MAINTENANCE_REQUIRED, _named(exc))
        except CommitUnknownError:
            return stopped(BuildOutcome.COMMIT_UNKNOWN)
        return done

    async def _plan(
        self,
        tenant_id: UUID,
        targets: Sequence[TargetIdentity],
        digest: str,
        generation: int,
        head: HeadBuild | None,
    ) -> BuildStart:
        caps = self._caps
        run_ids = [t.run_id for t in targets if t.run_id is not None]
        runs, flags = await self._store.runs(tenant_id, run_ids)
        if len(flags) > caps.flags:
            raise CaseCapError("FLAGS")
        ids = sorted({i for f in flags for i in (f.earlier, f.later)}, key=str)
        payments = await self._store.payments(tenant_id, ids)
        statuses = cases.member_statuses(payments, {r.manifest_id: r for r in runs}, dup.POLICIES)
        cases.check_flag_statuses(flags, statuses)
        credits = sorted({s.credit for s in statuses.values() if s.credit}, key=str)
        owners = await self._store.credit_owners(tenant_id, run_ids, credits) if credits else {}
        cases.verify_credits(statuses, owners)
        gaps = [
            cases.GapTarget(t.source, t.period, t.version_state)
            for t in targets
            if t.run_id is None
        ]
        pairs = [
            (
                c,
                cases.revision_content(c, payments, statuses, gaps, dup.POLICIES, tenant_id)
                if c.has_candidate
                else None,
            )
            for c in cases.components(flags, payments)
        ]
        open_cases = await self._store.open_cases(tenant_id, caps.open_cases)
        if len(open_cases) > caps.open_cases:
            raise CaseCapError("OPEN_CASES")
        decided = await self._store.decided(tenant_id, ids, caps.decided_per_payment)
        plan = cp.plan(
            tenant_id=tenant_id, generation=generation, components=pairs,
            open_cases=open_cases, decided=decided, caps=caps, new_id=uuid4,
        )  # fmt: skip
        return BuildStart(
            uuid4(), generation, head.generation if head else 0, tuple(targets), digest,
            cp.case_state_digest(open_cases), plan, cp.aggregate(pairs, statuses),
            int(caps.publish_seconds),
        )  # fmt: skip


# --- Reading cases and recording decisions (FR-12, FR-15, FR-18) ------------------------
# Every read is one statement, so its labels and rows come from one snapshot. A decision
# runs in the authorized unit of work: membership lock, then the tenant's shared case lock
# and the case row, then the fresh sign-in against the database clock, idempotency,
# currency, the checks, the decision, the transition and its audit, one commit.

PAGE_MAX = 100
OFFSET_MAX = 10_000
"""The furthest an offset page may start: numbered pages are for browsing, not export."""
DETAIL_PAGE_MAX = 200


@dataclass(frozen=True, slots=True)
class SourceRef:
    """A data source a case's payments came from.

    Attributes:
        code (str): The source code stored on each payment.
        name (str): Its display name.
    """

    code: str
    name: str


SEARCH_MAX = 100
_SOURCE_CODE = re.compile(r"[a-z][a-z0-9-]{0,31}")
_ID_START = re.compile(r"[0-9a-f-]{1,36}")


@dataclass(frozen=True, slots=True)
class CaseSearch:
    """A case search, already checked and escaped for SQL ``LIKE``.

    Attributes:
        supplier (str | None): ``%text%`` matching any member's supplier name, any case.
        id_start (str | None): ``text%`` matching the case ID's start.
        source (str | None): Only cases with a payment from this source.
    """

    supplier: str | None
    id_start: str | None
    source: str | None


def case_search(q: str | None, source: str | None) -> CaseSearch | None:
    """Check and escape a case search.

    Args:
        q (str | None): A case ID or its start, or part of a supplier name.
        source (str | None): A source code.

    Returns:
        CaseSearch | None: None when there is nothing to search for.

    Raises:
        InvalidRequestError: Blank or too long text, or a malformed source code.
    """
    if q is None and source is None:
        return None
    if source is not None and not _SOURCE_CODE.fullmatch(source):
        raise InvalidRequestError("invalid source")
    supplier = id_start = None
    if q is not None:
        text = " ".join(q.split())
        if not text or len(text) > SEARCH_MAX:
            raise InvalidRequestError(f"search must be 1 to {SEARCH_MAX} characters")
        # Wildcards are text to match, never patterns.
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        supplier = f"%{escaped}%"
        lowered = text.lower()
        id_start = f"{lowered}%" if _ID_START.fullmatch(lowered) else None
    return CaseSearch(supplier, id_start, source)


@dataclass(frozen=True, slots=True)
class CaseSummary:
    """One case as a list shows it.

    Attributes:
        id (UUID): The case.
        family (str): ``SAME_SUPPLIER`` or ``NEAR_ALIAS``.
        status (str): Its status.
        severity (str): The highest candidate severity (a ranking only).
        amount (str): The case amount ``a``.
        members (int): Distinct member payments ``n``.
        exposure (str): Potential exposure, never a confirmed loss.
        evidence_current (bool): The current build holds this revision.
        reasons (tuple[str, ...]): Why it can't be decided yet.
        version (int): The version a decision must quote.
        revision_no (int): The revision a decision must quote.
        sources (tuple[SourceRef, ...]): Where its member payments came from, by code.
        suppliers (tuple[str, ...]): Up to three distinct named suppliers of its payments.
        provenance (str): Its payments' records, credits included: ``PUBLISHED``,
            ``SYNTHETIC``, ``MIXED`` (both) or ``UNKNOWN`` (any unverified).
    """

    id: UUID
    family: str
    status: str
    severity: str
    amount: str
    members: int
    exposure: str
    evidence_current: bool
    reasons: tuple[str, ...]
    version: int
    revision_no: int
    sources: tuple[SourceRef, ...] = ()
    suppliers: tuple[str, ...] = ()
    provenance: str = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class CasePage:
    """A page of case summaries.

    Attributes:
        items (tuple[CaseSummary, ...]): The cases.
        next_cursor (str | None): Opaque; None on the last page.
        generation (int | None): The build generation the page was read at.
        total (int | None): Cases matching the filters, for offset pages; None with a
            cursor, or for an empty page past the end.
    """

    items: tuple[CaseSummary, ...]
    next_cursor: str | None
    generation: int | None
    total: int | None = None


@dataclass(frozen=True, slots=True)
class DecisionView:
    """A recorded decision, without who made it.

    Attributes:
        id (UUID): The decision.
        decision (str): The code.
        final (bool): Whether it decided the case.
        case_version (int): The version it was made at.
        revision_no (int): The revision it was made on.
        actor_role (str): The role that decided (FR-15).
        decided_at (str): ISO 8601, database clock.
    """

    id: UUID
    decision: str
    final: bool
    case_version: int
    revision_no: int
    actor_role: str
    decided_at: str


@dataclass(frozen=True, slots=True)
class CaseDetail:
    """One case with bounded history.

    Attributes:
        summary (CaseSummary): The case.
        anchor_payment_id (UUID): The original.
        superseded_by (UUID | None): Its absorber, if absorbed.
        origin_case_id (UUID | None): The case it split from.
        decisions (tuple[DecisionView, ...]): The latest 20.
        decisions_total (int): All of them.
        links (tuple[UUID, ...]): Decided cases it continues (at most 20).
        links_total (int): All of them.
    """

    summary: CaseSummary
    anchor_payment_id: UUID
    superseded_by: UUID | None
    origin_case_id: UUID | None
    decisions: tuple[DecisionView, ...]
    decisions_total: int
    links: tuple[UUID, ...]
    links_total: int


@dataclass(frozen=True, slots=True)
class PostDissolution:
    """The value of payments made after the supplier company's dissolution date.

    Gross: a payment later reversed by a matched credit still counts at its amount. It
    may overlap the duplicate figure and is never added to it.

    Attributes:
        gross_value (str | None): The distinct flagged payments' gross amount.
        payments (int | None): How many.
        credit_unresolved (int | None): How many have a contested, ambiguous or
            incomplete credit.
        current (bool): Every month with a current version has a run on current
            evidence; the other fields are null unless it does.
    """

    gross_value: str | None
    payments: int | None
    credit_unresolved: int | None
    current: bool


@dataclass(frozen=True, slots=True)
class TenantSummary:
    """The tenant's case evidence at a glance.

    Attributes:
        state (str): ``CURRENT``, ``REBUILDING``, ``STALE`` or ``NONE``.
        coverage (str | None): ``COMPLETE``, ``PARTIAL`` or ``NO_TARGETS`` when current.
        aggregate (str | None): Potential exposure in current detection evidence, decided
            cases included; None unless current. ``"0.00"`` only when complete.
        counts (dict[str, int]): Live case statuses of the current build's cases.
        covered_targets (int): Months with a current run (current build).
        gap_targets (int): Months without one (current build).
        historical (dict[str, str] | None): The last seal's values when not current.
        sources (tuple[SourceRef, ...]): The data sources in the current build.
        provenance (str | None): The latest build's months, combined as for a case; None
            before any build.
        exposure_by_status (dict[str, str]): The aggregate's cases' potential exposure by
            live status; empty unless the aggregate is shown.
        post_dissolution (PostDissolution): The separate anomaly figure.
    """

    state: str
    coverage: str | None
    aggregate: str | None
    counts: dict[str, int]
    covered_targets: int
    gap_targets: int
    historical: dict[str, str] | None
    sources: tuple[SourceRef, ...] = ()
    provenance: str | None = None
    exposure_by_status: dict[str, str] = field(default_factory=dict)
    post_dissolution: PostDissolution = field(
        default_factory=lambda: PostDissolution(None, None, None, current=False)
    )


@dataclass(frozen=True, slots=True)
class LockedCase:
    """A case row locked for a decision.

    Attributes:
        id (UUID): The case.
        status (str): Its status.
        version (int): Its version.
        revision_no (int): Its head revision.
    """

    id: UUID
    status: str
    version: int
    revision_no: int


@dataclass(frozen=True, slots=True)
class StoredDecision:
    """A decision found by its idempotency key.

    Attributes:
        id (UUID): The decision.
        case_id (UUID): Its case.
        request_digest (str): The request it answered.
    """

    id: UUID
    case_id: UUID
    request_digest: str


@dataclass(frozen=True, slots=True)
class DecisionResult:
    """A recorded (or replayed) decision and the case after it.

    Attributes:
        decision_id (UUID): The decision.
        decision (str): Its code.
        final (bool): Whether it decided the case.
        case (CaseSummary): The case now.
        replayed (bool): True when the key's earlier result was returned.
    """

    decision_id: UUID
    decision: str
    final: bool
    case: CaseSummary
    replayed: bool


class DuplicateKeyError(Exception):
    """Another request committed the same idempotency key first."""


class CaseTransaction(Protocol):
    """Case reads and decision writes in the caller's authorized transaction."""

    async def summary(self) -> TenantSummary:
        """The tenant summary (one statement)."""

    async def list_cases(
        self, status: Sequence[str], family: str | None, severity: str | None, limit: int,
        after: tuple[int, str, str] | None, search: CaseSearch | None = None, offset: int = 0,
    ) -> tuple[list[CaseSummary], int | None, int | None]:  # fmt: skip
        """A page of cases, its generation and the matching total (one statement)."""

    async def detail(self, case_id: UUID) -> CaseDetail | None:
        """One case with its bounded history (one statement)."""

    async def page(
        self, kind: str, case_id: UUID, limit: int, after: str | None
    ) -> list[dict[str, object]] | None:
        """A page of ``members``, ``flags``, ``decisions`` or ``links``; None if no case."""

    async def lock_case(self, tenant_id: UUID, case_id: UUID) -> LockedCase | None:
        """The shared case lock, then the case row ``FOR UPDATE``."""

    async def now(self) -> datetime:
        """The database clock, now."""

    async def decision(self, decision_id: UUID) -> tuple[str, bool] | None:
        """A decision's code and finality."""

    async def find_decision(self, directory: UUID, oid: UUID, key: UUID) -> StoredDecision | None:
        """A decision by the person's idempotency key."""

    async def current_build(self, case_id: UUID, revision_no: int) -> UUID | None:
        """The current build if it holds this revision of the case, else None."""

    async def insert_decision(self, row: dict[str, object]) -> None:
        """Insert the decision.

        Raises:
            DuplicateKeyError: The idempotency key was taken meanwhile.
        """

    async def transition(
        self, case_id: UUID, status: str, decision_id: UUID, expected_version: int
    ) -> int:
        """Move the case; the number of rows changed."""

    async def audit(
        self, tenant_id: UUID, pseudonym: str, action: str, case_id: UUID, reason: str,
        before: str | None, after: str | None, outcome: str = "SUCCEEDED",
    ) -> None:  # fmt: skip
        """Append the person's action (or refusal) to the audit log."""


def request_digest(case_id: UUID, decision: str, expected_version: int, revision_no: int) -> str:
    """Return the digest an idempotency key is bound to.

    Args:
        case_id (UUID): The case.
        decision (str): The code.
        expected_version (int): The quoted version.
        revision_no (int): The quoted revision.

    Returns:
        str: SHA-256, hex, over the length-prefixed fields.
    """
    import hashlib

    fields = ("decide", str(case_id), decision, str(expected_version), str(revision_no))
    return hashlib.sha256(b"".join(dup.field_bytes(f) for f in fields)).hexdigest()


_SEVERITY_RANK = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
DEFAULT_STATUSES = ("REVIEW_REQUIRED", "INCOMPLETE")
PAGE_KINDS = ("members", "flags", "decisions", "links")


def _encode_cursor(values: Sequence[object]) -> str:
    import base64
    import json

    raw = json.dumps([str(v) for v in values], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str, size: int) -> list[str]:
    import base64
    import binascii
    import json

    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, binascii.Error):
        raise InvalidRequestError("invalid cursor") from None
    if not isinstance(values, list) or len(values) != size:
        raise InvalidRequestError("invalid cursor")
    return [str(v) for v in values]


# A member's key sorts the original first, then by payment date, source and record:
# role (1) + date (8) + source padded to 32 + record (6) + payment ID (36).
_MEMBER_KEY = re.compile(r"[01][0-9]{8}[a-z][a-z0-9 -]{31}[0-9]{6}(?P<id>[0-9a-f-]{36})")


def _page_key(kind: str, value: str) -> str:
    # A flag's key is its pair key (SHA-256 hex); a member's is its sort key; every other
    # page is keyed by a UUID.
    if kind == "flags":
        if re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    elif kind == "members":
        match = _MEMBER_KEY.fullmatch(value)
        if match:
            try:
                UUID(match["id"])
                return value
            except ValueError:
                pass
    else:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    raise InvalidRequestError("invalid cursor")


def _day(value: object) -> date | None:
    return date.fromisoformat(value) if isinstance(value, str) else None


def member_company_status(row: dict[str, object]) -> str | None:
    """Return a member payment's company status on its payment date (SPA-15).

    From the linked profile's incorporation and dissolution dates only; the current
    status is never applied to a past date.

    Args:
        row (dict[str, object]): A member row with its linked company's columns.

    Returns:
        str | None: The date status, or None when the supplier has no linked company.
    """
    paid = _day(row.get("payment_date"))
    if row.get("company_number") is None or paid is None:
        return None
    company = CompanyDates(
        _day(row.get("company_incorporated_on")),
        _day(row.get("company_dissolved_on")),
        str(row.get("company_status") or ""),
    )
    return date_status(paid, company).value


class CaseService:
    """Case reads and human decisions, for people (never auditors in SPA-10)."""

    def __init__(self, identity: "IdentityService", gate: Gate) -> None:
        """Wire the ports.

        Args:
            identity (IdentityService): Authorizes and opens the transaction.
            gate (Gate): The startup gate; decisions wait for an OPEN window.
        """
        self._identity = identity
        self._gate = gate

    @asynccontextmanager
    async def _reading(self, token: str, tenant: str | None) -> AsyncIterator[CaseTransaction]:
        async with self._identity.authorize(token, tenant, Permission.CASE_READ) as request:
            _refuse_auditors(request.principal)
            yield request.transaction.cases()

    async def summary(self, token: str, tenant: str | None) -> TenantSummary:
        """Return the tenant's case summary.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            TenantSummary: State, coverage, aggregate and live counts.
        """
        async with self._identity.authorize(token, tenant, Permission.CASE_READ) as request:
            _refuse_auditors(request.principal)
            summary = await request.transaction.cases().summary()
            # The anomaly figure sits beside the duplicate one; it is never added to it.
            second = await request.transaction.anomalies().post_dissolution()
            return replace(summary, post_dissolution=second)

    async def list_cases(
        self,
        token: str,
        tenant: str | None,
        status: Sequence[str] | None,
        family: str | None,
        severity: str | None,
        limit: int,
        cursor: str | None,
        q: str | None = None,
        source: str | None = None,
        offset: int = 0,
    ) -> CasePage:
        """Return a page of cases, highest severity and exposure first.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (Sequence[str] | None): Statuses; open ones when None.
            family (str | None): A family filter.
            severity (str | None): A severity filter.
            limit (int): 1 to 100.
            cursor (str | None): The previous page's cursor.
            q (str | None): A case ID, or its start, or part of a member's supplier name.
            source (str | None): Only cases with a payment from this source.
            offset (int): Cases to skip, for numbered pages; never with a cursor.

        Returns:
            CasePage: The page. A rebuild between pages may reorder later pages.
        """
        if not 1 <= limit <= PAGE_MAX:
            raise InvalidRequestError("limit must be 1 to 100")
        if not 0 <= offset <= OFFSET_MAX or (offset and cursor is not None):
            raise InvalidRequestError(f"offset must be 0 to {OFFSET_MAX}, and not with a cursor")
        search = case_search(q, source)
        after = None
        if cursor is not None:
            rank, exposure, case_id = _decode_cursor(cursor, 3)
            # Checked here, so a malformed cursor never reaches the query.
            try:
                after = (int(rank), f"{cases.Exposure(exposure).amount:f}", str(UUID(case_id)))
            except ValueError:
                raise InvalidRequestError("invalid cursor") from None
            if after[0] not in _SEVERITY_RANK.values() or after[1].startswith("-"):
                raise InvalidRequestError("invalid cursor")
        async with self._reading(token, tenant) as cases_tx:
            rows, generation, total = await cases_tx.list_cases(
                tuple(status or DEFAULT_STATUSES),
                family,
                severity,
                limit + 1,
                after,
                search,
                offset,
            )
        page = rows[:limit]
        last = page[-1] if len(rows) > limit else None
        next_cursor = (
            _encode_cursor([_SEVERITY_RANK[last.severity], last.exposure, last.id])
            if last
            else None
        )
        # A count past a cursor is only what remains, so it is withheld.
        return CasePage(tuple(page), next_cursor, generation, total if cursor is None else None)

    async def detail(self, token: str, tenant: str | None, case_id: UUID) -> CaseDetail:
        """Return one case with its bounded history.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.

        Returns:
            CaseDetail: The case.

        Raises:
            NotFoundError: No such case in this tenant.
        """
        async with self._reading(token, tenant) as cases_tx:
            found = await cases_tx.detail(case_id)
        if found is None:
            raise NotFoundError("no such case in this tenant")
        return found

    async def page(
        self,
        token: str,
        tenant: str | None,
        kind: str,
        case_id: UUID,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[dict[str, object]], str | None]:
        """Return a page of a case's members, flags, decisions or links.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            kind (str): ``members``, ``flags``, ``decisions`` or ``links``.
            case_id (UUID): The case.
            limit (int): 1 to 200.
            cursor (str | None): The previous page's cursor.

        Returns:
            tuple[list[dict[str, object]], str | None]: Rows and the next cursor.

        Raises:
            NotFoundError: No such case in this tenant.
        """
        if kind not in PAGE_KINDS or not 1 <= limit <= DETAIL_PAGE_MAX:
            raise InvalidRequestError("invalid page")
        after = _page_key(kind, _decode_cursor(cursor, 1)[0]) if cursor is not None else None
        async with self._reading(token, tenant) as cases_tx:
            rows = await cases_tx.page(kind, case_id, limit + 1, after)
        if rows is None:
            raise NotFoundError("no such case in this tenant")
        page = rows[:limit]
        next_cursor = _encode_cursor([page[-1]["key"]]) if len(rows) > limit else None
        for row in page:
            row.pop("key", None)
            if kind == "members":
                row["source_name"] = source_name(str(row["source"]))
                row["company_on_payment_date"] = member_company_status(row)
        return page, next_cursor

    async def decide(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: cases.Decision,
        expected_version: int,
        revision_no: int,
        idempotency_key: UUID,
    ) -> DecisionResult:
        """Record a person's decision on a case, exactly once per key.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.
            decision (cases.Decision): The code.
            expected_version (int): The version the person saw.
            revision_no (int): The revision the person saw.
            idempotency_key (UUID): The person's key for this request.

        Returns:
            DecisionResult: The decision and the case after it; ``replayed`` when the key
            had already recorded this same request.

        Raises:
            NotFoundError: No such case here.
            ForbiddenError: Not permitted, or an auditor.
            StepUpRequiredError: No fresh sign-in at the database clock, after the waits.
            IdempotencyConflictError: The key answered a different request.
            EvidenceNotCurrentError: No current build holds the case's revision.
            NotDecidableError: The case isn't ``REVIEW_REQUIRED``.
            VersionConflictError: Another version or revision.
            RetryLaterError: A lost race or an unknown commit; the same request is safe.
        """
        try:
            await self._gate.check(Job.REPLAY)
        except WindowClosedError as exc:
            raise ServiceUnavailableError(str(exc)) from None
        digest = request_digest(case_id, decision.value, expected_version, revision_no)
        for attempt in (1, 2):
            try:
                return await self._decide_once(
                    token, tenant, case_id, decision, expected_version, revision_no,
                    idempotency_key, digest,
                )  # fmt: skip
            except DuplicateKeyError:
                if attempt == 2:
                    raise RetryLaterError("idempotency key race") from None
            except ConflictError as exc:
                await self._refused(token, tenant, case_id, exc.code)
                raise
            except _CommitUnknownError:
                return await self._readback(token, tenant, case_id, idempotency_key, digest)
        raise RetryLaterError("unreachable")  # pragma: no cover

    async def _decide_once(
        self,
        token: str,
        tenant: str | None,
        case_id: UUID,
        decision: cases.Decision,
        expected_version: int,
        revision_no: int,
        key: UUID,
        digest: str,
    ) -> DecisionResult:
        committing = False
        try:
            async with self._identity.authorize(token, tenant, Permission.CASE_DECIDE) as request:
                principal = request.principal
                _refuse_auditors(principal)
                person = principal.identity
                if not isinstance(person, HumanIdentity):
                    raise ForbiddenError("decisions are for people")
                tx = request.transaction.cases()
                case = await tx.lock_case(principal.tenant_id, case_id)
                if case is None:
                    raise NotFoundError("no such case in this tenant")
                # Checked again after the lock waits, against the database clock.
                require_fresh(principal, await tx.now())
                stored = await tx.find_decision(person.tid, person.oid, key)
                if stored is not None:
                    if (stored.case_id, stored.request_digest) != (case_id, digest):
                        raise IdempotencyConflictError("idempotency key reused")
                    return await self._result(tx, stored.id, case_id, replayed=True)
                build_id = await tx.current_build(case_id, case.revision_no)
                if build_id is None:
                    raise EvidenceNotCurrentError("evidence not current")
                if case.status != "REVIEW_REQUIRED":
                    raise NotDecidableError("not decidable")
                if (case.version, case.revision_no) != (expected_version, revision_no):
                    raise VersionConflictError("case changed")
                after = cases.DECISION_STATUS[decision]
                decision_id = uuid4()
                await tx.insert_decision(
                    {
                        "t": principal.tenant_id, "id": decision_id, "c": case_id,
                        "v": case.version, "r": case.revision_no, "b": build_id,
                        "d": decision.value, "tid": person.tid, "oid": person.oid,
                        "ps": principal.subject_pseudonym, "fp": dup.fingerprint(),
                        "key": key, "digest": digest,
                    }
                )  # fmt: skip
                status = (after or CaseState.REVIEW_REQUIRED).value
                if await tx.transition(case_id, status, decision_id, case.version) != 1:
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
            await request.transaction.cases().audit(
                principal.tenant_id, principal.subject_pseudonym, "case.decision_refused",
                case_id, code, None, None, outcome="REFUSED",
            )  # fmt: skip

    async def _result(
        self, tx: CaseTransaction, decision_id: UUID, case_id: UUID, *, replayed: bool
    ) -> DecisionResult:
        detail = await tx.detail(case_id)
        made = await tx.decision(decision_id)
        assert detail is not None and made is not None  # noqa: S101 - locked and visible
        code, final = made
        return DecisionResult(decision_id, code, final, detail.summary, replayed)

    async def _readback(
        self, token: str, tenant: str | None, case_id: UUID, key: UUID, digest: str
    ) -> DecisionResult:
        # One bounded readback after an unknown commit; never a second attempt.
        async with self._identity.authorize(token, tenant, Permission.CASE_DECIDE) as request:
            person = request.principal.identity
            assert isinstance(person, HumanIdentity)  # noqa: S101 - checked before the commit
            tx = request.transaction.cases()
            stored = await tx.find_decision(person.tid, person.oid, key)
            if stored is None or (stored.case_id, stored.request_digest) != (case_id, digest):
                raise RetryLaterError("outcome unknown")
            return await self._result(tx, stored.id, case_id, replayed=True)


class _CommitUnknownError(Exception):
    """The decision's commit began and failed; its outcome is unknown."""


def _refuse_auditors(principal: Principal) -> None:
    # Owner decision Q7: no case access for auditors in SPA-10 (FR-25 stays with SPA-32).
    if principal.engagement is not None or Role.AUDITOR in principal.roles:
        raise ForbiddenError("auditor case access is not available yet")
