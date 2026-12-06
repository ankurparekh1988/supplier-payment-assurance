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
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from spa.app.ingest import CommitUnknownError, TenantInactiveError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain import case_plan as cp
from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.case_plan import CaseCapError, CaseCaps, TargetIdentity
from spa.domain.cases import CaseInvariantError, FlagIn, PaymentIn, RunIn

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
        reason (str | None): The cap or invariant code, when there is one.
        build_id (UUID | None): The build, once started.
        generation (int | None): Its generation, once started.
        counts (dict[str, int]): The plan's totals, once computed.
    """

    outcome: BuildOutcome
    reason: str | None = None
    build_id: UUID | None = None
    generation: int | None = None
    counts: dict[str, int] = field(default_factory=dict)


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
