"""Duplicate and near-duplicate payment candidates (FR-4): one target version per run.

A run reads the target's complete coverage snapshot (every slot of its derived scope,
absent months included), then each current resolved slot in its own short transaction
under the per-version contract (R49): two statements per version, reconciled exactly.
Detection runs in memory (``spa.domain.duplicates``); publication is one transaction
that takes every slot's period lock in canonical order, rechecks the snapshot, writes the
run and its evidence, and seals it; the database refuses the seal unless everything
recomputes. Same inputs give the same run: nothing is written twice.

Every refusal is a distinct outcome, never zero candidates, and nothing is retried. A
lost commit is reconciled once, by run identity and digests. Logs carry counts and
identifiers only, never a name, a reference, a key or a hash of one.
"""

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID, uuid4

from spa.app.ingest import CommitUnknownError, MaintenanceRequiredError, TenantInactiveError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain import duplicates as dup

logger = logging.getLogger(__name__)

BACKLOG_DEFAULT: Final = 24
BACKLOG_MAX: Final = 100


class VersionNotFoundError(Exception):
    """No such version in this tenant."""


class StalePinsError(Exception):
    """A pinned version or the snapshot changed during the run: nothing is written."""


class MismatchError(Exception):
    """A committed run with this identity disagrees with this run's evidence."""


class ReconcileFailedError(Exception):
    """A lost commit couldn't be confirmed."""


@dataclass(frozen=True, slots=True)
class VersionRead:
    """One pinned version's rows, reconciled.

    Attributes:
        rows (tuple[dup.Row, ...]): Resolved non-zero payments kept for the run.
    """

    rows: tuple[dup.Row, ...]


@dataclass(frozen=True, slots=True)
class Published:
    """A committed run, as read back.

    Attributes:
        run_id (UUID): The run.
        evidence_digest (str): Its stored evidence digest.
        sealed_digest (str | None): Its seal's digest; None when unsealed (never expected).
        counts (tuple[object, ...]): Its stored counts, in column order.
    """

    run_id: UUID
    evidence_digest: str
    sealed_digest: str | None
    counts: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class Evidence:
    """Everything one publication writes.

    Attributes:
        run_id (UUID): The new run's id.
        target (dup.Target): The target version.
        fingerprint (str): The rule fingerprint.
        caps_fingerprint (str): The operational envelope's fingerprint.
        slots (tuple[dup.Slot, ...]): The snapshot.
        snapshot_digest (str): Its digest.
        counts (tuple[object, ...]): The run's counts, in column order.
        evidence_digest (str): The evidence digest.
        detection (dup.Detection): Flags and reversal rows.
    """

    run_id: UUID
    target: dup.Target
    fingerprint: str
    caps_fingerprint: str
    slots: tuple[dup.Slot, ...]
    snapshot_digest: str
    counts: tuple[object, ...]
    evidence_digest: str
    detection: dup.Detection


class DuplicateStore(Protocol):
    """The worker's duplicate-detection transactions."""

    async def target(self, tenant_id: UUID, manifest_id: UUID) -> tuple[str, date]:
        """The version's source and period; raises VersionNotFoundError."""
        ...

    async def snapshot(
        self, tenant_id: UUID, source: str, periods: Sequence[date]
    ) -> list[dup.Slot]:
        """Every slot's current state, absent months included."""
        ...

    async def read_version(
        self, tenant_id: UUID, manifest_id: UUID, amounts: frozenset[Decimal] | None
    ) -> VersionRead:
        """One pinned version's resolved non-zero rows (optionally amount-filtered)."""
        ...

    async def keys(self, tenant_id: UUID, suppliers: Sequence[UUID]) -> dict[UUID, str]:
        """Each supplier's ``name-norm/1`` key."""
        ...

    async def publish(self, tenant_id: UUID, evidence: Evidence) -> float | None:
        """Write and seal the run; the lock hold in seconds, or None if it existed.

        Raises StalePinsError when the snapshot changed, CommitUnknownError when the
        commit's outcome is unknown.
        """
        ...

    async def published(
        self, tenant_id: UUID, source: str, manifest_id: UUID, fingerprint: str, snapshot: str
    ) -> Published | None:
        """The committed run with this identity, if any."""
        ...

    async def backlog(
        self, tenant_id: UUID, sources: Sequence[str], start: date | None, limit: int
    ) -> list[tuple[UUID, date]]:
        """Current resolved versions without a current run, oldest period first."""
        ...


class Outcome(StrEnum):
    """How one detection ended."""

    DETECTED = "DETECTED"
    ALREADY_DETECTED = "ALREADY_DETECTED"
    NOT_READY = "NOT_READY"
    NOT_FOUND = "NOT_FOUND"
    UNSUPPORTED_SOURCE = "UNSUPPORTED_SOURCE"
    SCOPE_EXCEEDED = "SCOPE_EXCEEDED"
    CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
    CANDIDATE_OVERFLOW = "CANDIDATE_OVERFLOW"
    STALE_PINS = "STALE_PINS"
    TENANT_INACTIVE = "TENANT_INACTIVE"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    RULE_NOT_FROZEN = "RULE_NOT_FROZEN"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"
    MAINTENANCE_REQUIRED = "MAINTENANCE_REQUIRED"
    FAILED = "FAILED"


SUCCEEDED = frozenset({Outcome.DETECTED, Outcome.ALREADY_DETECTED})
DETERMINISTIC = frozenset(
    {
        Outcome.NOT_READY,
        Outcome.NOT_FOUND,
        Outcome.UNSUPPORTED_SOURCE,
        Outcome.SCOPE_EXCEEDED,
        Outcome.CAPACITY_EXCEEDED,
        Outcome.CANDIDATE_OVERFLOW,
    }
)
"""Refusals a batch reports and moves past; anything else stops the batch."""


@dataclass(frozen=True, slots=True)
class DetectResult:
    """How one detection ended.

    Attributes:
        manifest_id (UUID): The target version.
        outcome (Outcome): The outcome.
        run_id (UUID | None): The run, when published or found.
        complete (bool | None): No gap slot, unaligned date or incomplete coverage.
        flags (int | None): Flags published.
        suppressed (int | None): Of which suppressed by a matched reversal.
        reversal_rows (int | None): Reversal rows published.
        cap (str | None): The cap exceeded, if any.
        work (dict[str, int] | None): Counted work.
        seconds (float | None): Whole-run wall time.
        lock_hold (float | None): Publication lock hold, seconds.
        published (tuple[datetime, datetime] | None): When this run's publication began and
            ended (UTC), lock waits included; None if it didn't publish.
    """

    manifest_id: UUID
    outcome: Outcome
    run_id: UUID | None = None
    complete: bool | None = None
    flags: int | None = None
    suppressed: int | None = None
    reversal_rows: int | None = None
    cap: str | None = None
    work: dict[str, int] | None = None
    seconds: float | None = None
    lock_hold: float | None = None
    published: tuple[datetime, datetime] | None = None

    @property
    def ok(self) -> bool:
        """Whether the target has a published run for its current snapshot.

        Returns:
            bool: True on success.
        """
        return self.outcome in SUCCEEDED


def counts(slots: Sequence[dup.Slot], detection: dup.Detection) -> tuple[object, ...]:
    """Return a run's counts, in stored column order.

    Args:
        slots (Sequence[dup.Slot]): The snapshot.
        detection (dup.Detection): The computed evidence.

    Returns:
        tuple[object, ...]: Database-recounted counts, then application aggregates.
    """
    flags = detection.flags
    revs = detection.reversals
    agg = detection.aggregates

    def by_rule(rule: dup.Rule) -> int:
        return sum(1 for f in flags if f.rule is rule)

    def by_status(status: dup.Reversal) -> int:
        return sum(1 for r in revs if r.status is status)

    return (
        len(slots),
        sum(1 for s in slots if s.state is not dup.SlotState.CURRENT_RESOLVED),
        len(flags),
        *(by_rule(r) for r in dup.Rule),
        sum(1 for f in flags if f.reversal is dup.Reversal.MATCHED),
        len(revs),
        by_status(dup.Reversal.MATCHED),
        by_status(dup.Reversal.CONTESTED),
        by_status(dup.Reversal.AMBIGUOUS_CREDIT),
        by_status(dup.Reversal.INCOMPLETE),
        agg.eligible,
        agg.below_floor_pairs,
        agg.below_floor_amount,
        agg.swap_not_checked,
        agg.unaligned,
        agg.gap_payments,
        agg.reversal_none,
        agg.reversal_incomplete_unseen,
    )


def evidence_digest(
    tenant_id: UUID,
    target: dup.Target,
    fingerprint: str,
    snapshot: str,
    run_counts: Sequence[object],
    detection: dup.Detection,
) -> str:
    """Return a run's evidence digest, as the database's seal recomputes it.

    Args:
        tenant_id (UUID): The tenant.
        target (dup.Target): The target.
        fingerprint (str): The rule fingerprint.
        snapshot (str): The snapshot digest.
        run_counts (Sequence[object]): The run's counts.
        detection (dup.Detection): The evidence.

    Returns:
        str: SHA-256, hex.
    """
    return dup.evidence_digest(
        (tenant_id, target.policy.source, target.manifest_id, fingerprint, snapshot),
        run_counts,
        [dup.flag_values(f) for f in detection.flags],
        [dup.reversal_values(r) for r in detection.reversals],
    )


def _complete(slots: Sequence[dup.Slot], detection: dup.Detection) -> bool:
    agg = detection.aggregates
    gaps = any(s.state is not dup.SlotState.CURRENT_RESOLVED for s in slots)
    return not (gaps or agg.unaligned or agg.gap_payments or agg.reversal_incomplete_unseen)


class Detector:
    """The detection use case: one tenant, one target version per call."""

    def __init__(
        self,
        store: DuplicateStore,
        gate: Gate,
        expected_fingerprint: str | None = dup.EXPECTED_FINGERPRINT,
        caps: dup.Caps | None = None,
        policies: dict[str, dup.SourcePolicy] | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            store (DuplicateStore): The worker's database identity.
            gate (Gate): The window gate; detection runs only when the window is OPEN.
            expected_fingerprint (str | None): The approved rule's fingerprint.
            caps (dup.Caps | None): The operational envelope (provisional defaults).
            policies (dict[str, dup.SourcePolicy] | None): Approved source policies.
        """
        self._store = store
        self._gate = gate
        self._expected = expected_fingerprint
        self._caps = caps or dup.Caps()
        self._policies = dup.POLICIES if policies is None else policies

    async def run(self, tenant_id: UUID, manifest_id: UUID) -> DetectResult:
        """Detect one target version's candidates, or confirm its run exists.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The target version.

        Returns:
            DetectResult: How it ended; never raises for an expected refusal.
        """
        began = time.perf_counter()
        try:
            fingerprint = dup.require_frozen(self._expected)
            await self._gate.check(Job.INGEST)
        except dup.RuleNotFrozenError:
            return self._done(DetectResult(manifest_id, Outcome.RULE_NOT_FROZEN))
        except WindowClosedError:
            return self._done(DetectResult(manifest_id, Outcome.WINDOW_CLOSED))
        try:
            return self._done(await self._run(tenant_id, manifest_id, fingerprint, began))
        except dup.CapExceededError as exc:
            outcome = Outcome.CANDIDATE_OVERFLOW if exc.candidate else Outcome.CAPACITY_EXCEEDED
            return self._done(DetectResult(manifest_id, outcome, cap=exc.cap))
        except Exception as exc:
            return self._done(DetectResult(manifest_id, _refused(exc)))

    async def _run(
        self, tenant_id: UUID, manifest_id: UUID, fingerprint: str, began: float
    ) -> DetectResult:
        prepared = await self.prepare(tenant_id, manifest_id, fingerprint)
        if isinstance(prepared, DetectResult):
            return prepared
        evidence = prepared
        slots, detection = evidence.slots, evidence.detection
        await self._gate.check(Job.INGEST)
        started = datetime.now(UTC)
        try:
            lock_hold = await self._store.publish(tenant_id, evidence)
            created = lock_hold is not None
        except CommitUnknownError:
            lock_hold, created = None, True  # the readback decides
        # When the publication ran, so concurrent ones can be shown to overlap.
        published = None if lock_hold is None else (started, datetime.now(UTC))
        found = await self._readback(tenant_id, evidence)
        return DetectResult(
            manifest_id,
            Outcome.DETECTED if created else Outcome.ALREADY_DETECTED,
            found.run_id,
            _complete(slots, detection),
            len(detection.flags),
            sum(1 for f in detection.flags if f.reversal is dup.Reversal.MATCHED),
            len(detection.reversals),
            work=detection.work,
            seconds=time.perf_counter() - began,
            lock_hold=lock_hold,
            published=published,
        )

    async def prepare(
        self, tenant_id: UUID, manifest_id: UUID, fingerprint: str
    ) -> Evidence | DetectResult:
        """Snapshot, read and compute one target's run without publishing it.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The target version.
            fingerprint (str): The frozen rule's fingerprint.

        Returns:
            Evidence | DetectResult: What publication would write, or the refusal (or
            the existing run) that stops before any computation.

        Raises:
            dup.CapExceededError: A cap was exceeded.
        """
        source, period = await self._store.target(tenant_id, manifest_id)
        policy = self._policies.get(source)
        if policy is None:
            return DetectResult(manifest_id, Outcome.UNSUPPORTED_SOURCE)
        months = dup.scope(policy, period)
        if len(months) > dup.v_max(policy):
            return DetectResult(manifest_id, Outcome.SCOPE_EXCEEDED)
        slots = tuple(await self._store.snapshot(tenant_id, source, months))
        target_slot = next(s for s in slots if s.period == period)
        if (
            target_slot.state is not dup.SlotState.CURRENT_RESOLVED
            or target_slot.manifest_id != manifest_id
        ):
            return DetectResult(manifest_id, Outcome.NOT_READY)
        target = dup.Target(policy, period, manifest_id)
        snapshot = dup.snapshot_digest(source, slots)
        found = await self._store.published(tenant_id, source, manifest_id, fingerprint, snapshot)
        if found is not None:
            _check_sealed(found, None)
            return DetectResult(manifest_id, Outcome.ALREADY_DETECTED, found.run_id)
        rows = await self._read(tenant_id, manifest_id, slots)
        suppliers = sorted({r.supplier for r in rows}, key=str)
        await self._gate.check(Job.INGEST)
        keys = await self._store.keys(tenant_id, suppliers)
        caps = self._caps
        detection = await asyncio.to_thread(dup.detect, target, slots, rows, keys, caps)
        run_counts = counts(slots, detection)
        digest = evidence_digest(tenant_id, target, fingerprint, snapshot, run_counts, detection)
        return Evidence(
            uuid4(), target, fingerprint, caps.fingerprint(), slots, snapshot, run_counts,
            digest, detection,
        )  # fmt: skip

    async def _read(
        self, tenant_id: UUID, manifest_id: UUID, slots: Sequence[dup.Slot]
    ) -> list[dup.Row]:
        # The target first: its positive amounts decide which rows elsewhere can match.
        await self._gate.check(Job.INGEST)
        own = (await self._store.read_version(tenant_id, manifest_id, None)).rows
        amounts = frozenset(r.amount for r in own if r.amount > 0)
        rows = list(own)
        for slot in slots:
            if slot.state is not dup.SlotState.CURRENT_RESOLVED or slot.manifest_id == manifest_id:
                continue
            assert slot.manifest_id is not None  # noqa: S101 - CURRENT_RESOLVED has one
            await self._gate.check(Job.INGEST)
            read = await self._store.read_version(tenant_id, slot.manifest_id, amounts)
            rows.extend(read.rows)
            if len(rows) > self._caps.rows:
                raise dup.CapExceededError("rows")
        return rows

    async def _readback(self, tenant_id: UUID, evidence: Evidence) -> Published:
        # One fresh read by identity; missing or unreadable is never success.
        target = evidence.target
        try:
            found = await self._store.published(
                tenant_id, target.policy.source, target.manifest_id, evidence.fingerprint,
                evidence.snapshot_digest,
            )  # fmt: skip
        except Exception as exc:
            logger.warning("duplicates.readback_failed error=%s", type(exc).__name__)
            raise ReconcileFailedError from None
        if found is None:
            raise ReconcileFailedError
        _check_sealed(found, evidence)
        return found

    @staticmethod
    def _done(result: DetectResult) -> DetectResult:
        # Counts and identifiers only.
        logger.info(
            "duplicates.finished manifest=%s outcome=%s run=%s complete=%s flags=%s "
            "suppressed=%s reversal_rows=%s cap=%s ms=%s lock_ms=%s",
            result.manifest_id,
            result.outcome.value,
            result.run_id or "-",
            "-" if result.complete is None else str(result.complete).lower(),
            "-" if result.flags is None else result.flags,
            "-" if result.suppressed is None else result.suppressed,
            "-" if result.reversal_rows is None else result.reversal_rows,
            result.cap or "-",
            "-" if result.seconds is None else round(result.seconds * 1000),
            "-" if result.lock_hold is None else round(result.lock_hold * 1000),
        )
        return result


def _check_sealed(found: Published, evidence: Evidence | None) -> None:
    if found.sealed_digest is None or found.sealed_digest != found.evidence_digest:
        raise MismatchError
    if evidence is not None and (
        found.evidence_digest != evidence.evidence_digest or found.counts != evidence.counts
    ):
        raise MismatchError


def _refused(exc: Exception) -> Outcome:
    mapped = {
        VersionNotFoundError: Outcome.NOT_FOUND,
        StalePinsError: Outcome.STALE_PINS,
        TenantInactiveError: Outcome.TENANT_INACTIVE,
        WindowClosedError: Outcome.WINDOW_CLOSED,
        MismatchError: Outcome.MISMATCH,
        ReconcileFailedError: Outcome.UNKNOWN,
    }
    if isinstance(exc, MaintenanceRequiredError):
        # Refused before its first write; the owner's maintenance of the stage clears it.
        logger.warning("duplicates.maintenance_required relations=%s", ",".join(exc.relations))
        return Outcome.MAINTENANCE_REQUIRED
    for kind, outcome in mapped.items():
        if isinstance(exc, kind):
            return outcome
    logger.warning("duplicates.failed error=%s", type(exc).__name__)
    return Outcome.FAILED


async def backlog(
    detector: Detector,
    store: DuplicateStore,
    tenant_id: UUID,
    start: date | None,
    limit: int,
) -> tuple[list[DetectResult], date | None]:
    """Detect the tenant's oldest targets without a current run, at most ``limit``.

    Each target is attempted at most once. Deterministic refusals are reported and the
    batch continues; any other failure stops it. No automatic retry.

    Args:
        detector (Detector): The use case.
        store (DuplicateStore): Its store.
        tenant_id (UUID): The tenant.
        start (date | None): The earliest period to consider (``--from-period``).
        limit (int): At most this many targets, 1-100.

    Returns:
        tuple[list[DetectResult], date | None]: The results, and the period after the
        last one attempted (pass as ``--from-period`` to move past permanent refusals).

    Raises:
        ValueError: The limit is out of bounds.
    """
    if not 1 <= limit <= BACKLOG_MAX:
        raise ValueError("limit must be between 1 and 100")
    targets = await store.backlog(tenant_id, sorted(dup.POLICIES), start, limit)
    results: list[DetectResult] = []
    after: date | None = None
    for manifest_id, period in targets:
        result = await detector.run(tenant_id, manifest_id)
        results.append(result)
        after = _next_month(period)
        if not (result.ok or result.outcome in DETERMINISTIC):
            break
    return results, after


def _next_month(period: date) -> date:
    return date(period.year + period.month // 12, period.month % 12 + 1, 1)


async def affected(
    detector: Detector, store: DuplicateStore, tenant_id: UUID, manifest_id: UUID
) -> list[DetectResult]:
    """Detect the targets whose read scope holds a newly resolved version.

    Bounded fan-out: only targets of the same source whose derived scope contains the
    version's period, and only those without a current run (at most ``V_max``).

    Args:
        detector (Detector): The use case.
        store (DuplicateStore): Its store.
        tenant_id (UUID): The tenant.
        manifest_id (UUID): The version just resolved.

    Returns:
        list[DetectResult]: One per target attempted, stopping at the first failure that
        isn't a deterministic refusal.
    """
    source, period = await store.target(tenant_id, manifest_id)
    policy = dup.POLICIES.get(source)
    if policy is None:
        return []
    earliest = date(period.year - 2, period.month, 1)
    candidates = await store.backlog(tenant_id, [source], earliest, BACKLOG_MAX)
    results: list[DetectResult] = []
    for target, target_period in candidates:
        if period not in dup.scope(policy, target_period):
            continue
        result = await detector.run(tenant_id, target)
        results.append(result)
        if not (result.ok or result.outcome in DETERMINISTIC):
            break
    return results
