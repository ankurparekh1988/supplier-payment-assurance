"""Payment anomalies (SPA-16): one target version per run, over a pinned detection.

A run pins the target version, its current duplicate run, the scope slots and the
tenant's company evidence, then evaluates ``anom/1`` in memory and writes the run, its
flags and its case changes in one transaction that re-checks every pin. The same pins
give the same run: nothing is written twice. Every refusal is a distinct outcome and
nothing is retried. Logs carry counts and identifiers only.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID

from spa.app.ingest import MaintenanceRequiredError, TenantInactiveError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.app.screening import CheckState, LatestChecks, Link, Supplier, identity
from spa.domain import anomalies as anom
from spa.domain import anomaly_cases as ac
from spa.domain import duplicates as dup

logger = logging.getLogger(__name__)

BACKLOG_MAX: Final = 100


class VersionNotFoundError(Exception):
    """No such version in this tenant."""


class StalePinsError(Exception):
    """A pin changed between reading and writing: nothing is written."""


class Outcome(StrEnum):
    """How one anomaly run ended."""

    EVALUATED = "EVALUATED"
    ALREADY_CURRENT = "ALREADY_CURRENT"
    NOT_READY = "NOT_READY"
    NOT_FOUND = "NOT_FOUND"
    RULE_NOT_FROZEN = "RULE_NOT_FROZEN"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    TENANT_INACTIVE = "TENANT_INACTIVE"
    MAINTENANCE_REQUIRED = "MAINTENANCE_REQUIRED"
    STALE_PINS = "STALE_PINS"
    FAILED = "FAILED"


SUCCEEDED: Final = frozenset({Outcome.EVALUATED, Outcome.ALREADY_CURRENT})
DETERMINISTIC: Final = frozenset({Outcome.NOT_READY, Outcome.NOT_FOUND})
"""Refusals a batch reports and moves past; anything else stops the batch."""


@dataclass(frozen=True, slots=True)
class Pins:
    """Everything a run rests on; any change is a new run.

    Attributes:
        manifest_id (UUID): The target version.
        source (str): Its source.
        period (date): Its month.
        dup_run_id (UUID): The target's current duplicate run.
        slots (tuple[dup.Slot, ...]): Every scope slot's state, absent months included.
        snapshot_digest (str): The slots' digest.
        company_digest (str): Links, profile checks, re-checks and the watermark.
        company_watermark (datetime | None): The latest link or check time in the tenant.
        company_rows (int): How many link and check rows the tenant has; rows are stamped
            when inserted, so a late commit moves this and not the watermark.
        rule_fingerprint (str): The frozen ``anom/1``.
    """

    manifest_id: UUID
    source: str
    period: date
    dup_run_id: UUID
    slots: tuple[dup.Slot, ...]
    snapshot_digest: str
    company_digest: str
    company_watermark: datetime | None
    company_rows: int
    rule_fingerprint: str


@dataclass(frozen=True, slots=True)
class Inputs:
    """What a run evaluates.

    Attributes:
        rows (tuple[dup.Row, ...]): Every resolved non-zero row of the current scope slots.
        reversals (Mapping): Each target positive's reversal status and matched credit.
        companies (Mapping): Company-form target suppliers' evidence.
        source_rows (int): The target version's published rows, resolved or not.
    """

    rows: tuple[dup.Row, ...]
    reversals: Mapping[UUID, tuple[dup.Reversal, UUID | None]]
    companies: Mapping[UUID, anom.CompanyEvidence]
    source_rows: int


@dataclass(frozen=True, slots=True)
class ProfileRow:
    """The stored profile check a link rests on.

    Attributes:
        id (UUID): The check.
        number (str): Company number.
        incorporated_on (date | None): Date of creation.
        dissolved_on (date | None): Date of cessation.
        status (str): Raw status, as stored.
        checked_at (datetime): When it was read.
    """

    id: UUID
    number: str
    incorporated_on: date | None
    dissolved_on: date | None
    status: str
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class AnomalyResult:
    """How one run ended.

    Attributes:
        manifest_id (UUID): The target version.
        outcome (Outcome): The outcome.
        run_id (UUID | None): The run written or found.
        counts (Mapping[str, int]): Eligibility and outcome counts.
        cases (Mapping[str, int]): Case changes by kind.
    """

    manifest_id: UUID
    outcome: Outcome
    run_id: UUID | None = None
    counts: Mapping[str, int] | None = None
    cases: Mapping[str, int] | None = None

    @property
    def ok(self) -> bool:
        """Whether the target has a run for its current pins.

        Returns:
            bool: True on success.
        """
        return self.outcome in SUCCEEDED


Plan = Sequence[tuple[ac.Change, UUID, ac.CaseContent | None]]


class AnomalyStore(Protocol):
    """The worker's anomaly transactions."""

    async def pins(self, tenant_id: UUID, manifest_id: UUID) -> Pins | None:
        """The run's pins; None when not ready. Raises VersionNotFoundError."""
        ...

    async def current(self, tenant_id: UUID, pins: Pins) -> UUID | None:
        """The committed run with exactly these pins, if any."""
        ...

    async def inputs(self, tenant_id: UUID, pins: Pins) -> Inputs:
        """Rows, reversals and company evidence under the pins."""
        ...

    async def cases(self, tenant_id: UUID, source: str, period: date) -> list[ac.ExistingCase]:
        """The target's stored cases."""
        ...

    async def write(
        self,
        tenant_id: UUID,
        pins: Pins,
        evaluation: anom.Evaluation,
        contents: Mapping[UUID, ac.CaseContent],
        plan: Plan,
        existing: Sequence[ac.ExistingCase],
        counts: Mapping[str, int],
    ) -> UUID:
        """Re-check the pins and cases, write the run, flags and case changes.

        Raises StalePinsError when anything moved.
        """
        ...

    async def backlog(self, tenant_id: UUID, limit: int) -> list[UUID]:
        """Targets with a current duplicate run and no current anomaly run."""
        ...


def company_evidence(
    suppliers: Iterable[Supplier],
    links: Mapping[UUID, Link],
    latest: Mapping[UUID, LatestChecks],
    profiles: Mapping[UUID, ProfileRow],
    targets: set[UUID],
) -> dict[UUID, anom.CompanyEvidence]:
    """Return each company-form target supplier's evidence, from stored rows only.

    Args:
        suppliers (Iterable[Supplier]): The tenant's suppliers.
        links (Mapping[UUID, Link]): Current link versions.
        latest (Mapping[UUID, LatestChecks]): Latest checks.
        profiles (Mapping[UUID, ProfileRow]): Stored profiles, by check id.
        targets (set[UUID]): The suppliers the run evaluates.

    Returns:
        dict[UUID, anom.CompanyEvidence]: A fact, or why there is none.
    """
    out: dict[UUID, anom.CompanyEvidence] = {}
    for s in suppliers:
        if s.id not in targets:
            continue
        found = identity(s, links.get(s.id), latest.get(s.id))
        link = found.link
        if found.state is CheckState.NOT_APPLICABLE:
            continue
        if link is None:
            out[s.id] = anom.Gap.COMPANY_NOT_LINKED
            continue
        profile = profiles.get(link.profile_check_id) if link.profile_check_id else None
        if found.state is not CheckState.COMPLETE or profile is None or link.method is None:
            out[s.id] = anom.Gap.COMPANY_EVIDENCE_UNRELIABLE
            continue
        out[s.id] = anom.CompanyFact(
            profile.number, profile.incorporated_on, profile.dissolved_on, profile.status,
            profile.checked_at, link.method.value, link.version, profile.id,
        )  # fmt: skip
    return out


def _covered(
    policy: dup.SourcePolicy, row: dup.Row, target: date, states: Mapping[date, dup.SlotState]
) -> bool:
    if not dup.aligned(policy, row):
        return False
    if row.amount < 0:
        months = anom.credit_slots(policy, row)
    else:
        months = anom.history_slots(policy, row, target)
    return all(states.get(m) is dup.SlotState.CURRENT_RESOLVED for m in months)


def run_counts(
    policy: dup.SourcePolicy, pins: Pins, inputs: Inputs, evaluation: anom.Evaluation
) -> dict[str, int]:
    """Return a run's eligibility and outcome counts, each level separately.

    Args:
        policy (dup.SourcePolicy): The source policy.
        pins (Pins): The pins.
        inputs (Inputs): The inputs.
        evaluation (anom.Evaluation): The evaluation.

    Returns:
        dict[str, int]: Source, resolved and date-covered rows, flags, and per kind the
        flagged, clear, not-applicable and per-reason gap counts.
    """
    states = {s.period: s.state for s in pins.slots}
    targets = [r for r in inputs.rows if r.period == pins.period]
    out: dict[str, int] = {
        "source_rows": inputs.source_rows,
        "resolved_rows": len(targets),
        "date_covered_rows": sum(1 for r in targets if _covered(policy, r, pins.period, states)),
        "flags": len(evaluation.flags),
        "flagged_payments": len({f.payment.id for f in evaluation.flags}),
    }
    for (kind, verdict, gap), n in sorted(evaluation.counts.items(), key=str):
        key = f"{kind.value}.{verdict.value}" + ("" if gap is None else f".{gap.value}")
        out[key] = n
    return out


class AnomalyRunner:
    """The anomaly use case: one tenant, one target version per call."""

    def __init__(
        self,
        store: AnomalyStore,
        gate: Gate,
        expected_fingerprint: str | None = anom.EXPECTED_FINGERPRINT,
        policies: Mapping[str, dup.SourcePolicy] | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            store (AnomalyStore): The worker's database identity.
            gate (Gate): The window gate; runs only when the window allows ingestion.
            expected_fingerprint (str | None): The approved rule's fingerprint.
            policies (Mapping | None): Approved source policies.
        """
        self._store = store
        self._gate = gate
        self._expected = expected_fingerprint
        self._policies = dup.POLICIES if policies is None else policies

    async def run(self, tenant_id: UUID, manifest_id: UUID) -> AnomalyResult:
        """Evaluate one target version, or confirm its run exists.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The target version.

        Returns:
            AnomalyResult: How it ended; never raises for an expected refusal.
        """
        try:
            fingerprint = anom.require_frozen(self._expected)
            await self._gate.check(Job.INGEST)
        except dup.RuleNotFrozenError:
            return _done(AnomalyResult(manifest_id, Outcome.RULE_NOT_FROZEN))
        except WindowClosedError:
            return _done(AnomalyResult(manifest_id, Outcome.WINDOW_CLOSED))
        try:
            return _done(await self._run(tenant_id, manifest_id, fingerprint))
        except Exception as exc:
            return _done(AnomalyResult(manifest_id, _refused(exc)))

    async def backlog(self, tenant_id: UUID, limit: int) -> list[AnomalyResult]:
        """Run the tenant's targets without a current anomaly run, at most ``limit``.

        Each target is attempted once. Deterministic refusals are reported and the batch
        continues; any other failure stops it. No automatic retry.

        Args:
            tenant_id (UUID): The tenant.
            limit (int): At most this many targets, 1-100.

        Returns:
            list[AnomalyResult]: One per target attempted.

        Raises:
            ValueError: The limit is out of bounds.
        """
        if not 1 <= limit <= BACKLOG_MAX:
            raise ValueError("limit must be between 1 and 100")
        results: list[AnomalyResult] = []
        for manifest_id in await self._store.backlog(tenant_id, limit):
            result = await self.run(tenant_id, manifest_id)
            results.append(result)
            if not (result.ok or result.outcome in DETERMINISTIC):
                break
        return results

    async def _run(self, tenant_id: UUID, manifest_id: UUID, fingerprint: str) -> AnomalyResult:
        pins = await self._store.pins(tenant_id, manifest_id)
        policy = None if pins is None else self._policies.get(pins.source)
        if pins is None or policy is None or pins.rule_fingerprint != fingerprint:
            return AnomalyResult(manifest_id, Outcome.NOT_READY)
        found = await self._store.current(tenant_id, pins)
        if found is not None:
            return AnomalyResult(manifest_id, Outcome.ALREADY_CURRENT, found)
        await self._gate.check(Job.INGEST)
        inputs = await self._store.inputs(tenant_id, pins)
        evaluation = await asyncio.to_thread(
            anom.evaluate, policy, pins.period, inputs.rows, pins.slots, inputs.companies
        )
        contents = ac.contents(evaluation, inputs.reversals, inputs.companies, source=pins.source)
        existing = await self._store.cases(tenant_id, pins.source, pins.period)
        plan = ac.plan_cases((pins.source, pins.period), contents, existing)
        counts = run_counts(policy, pins, inputs, evaluation)
        await self._gate.check(Job.INGEST)
        run_id = await self._store.write(
            tenant_id, pins, evaluation, contents, plan, existing, counts
        )
        changes = Counter(change.value for change, _, _ in plan)
        return AnomalyResult(manifest_id, Outcome.EVALUATED, run_id, counts, dict(changes))


def _done(result: AnomalyResult) -> AnomalyResult:
    # Counts and identifiers only.
    counts = result.counts or {}
    logger.info(
        "anomalies.finished manifest=%s outcome=%s run=%s flags=%s cases=%s",
        result.manifest_id,
        result.outcome.value,
        result.run_id or "-",
        counts.get("flags", "-"),
        ",".join(f"{k}:{v}" for k, v in sorted((result.cases or {}).items())) or "-",
    )
    return result


def _refused(exc: Exception) -> Outcome:
    mapped = {
        VersionNotFoundError: Outcome.NOT_FOUND,
        StalePinsError: Outcome.STALE_PINS,
        TenantInactiveError: Outcome.TENANT_INACTIVE,
        WindowClosedError: Outcome.WINDOW_CLOSED,
    }
    if isinstance(exc, MaintenanceRequiredError):
        logger.warning("anomalies.maintenance_required relations=%s", ",".join(exc.relations))
        return Outcome.MAINTENANCE_REQUIRED
    for kind, outcome in mapped.items():
        if isinstance(exc, kind):
            return outcome
    logger.warning("anomalies.failed error=%s", type(exc).__name__)
    return Outcome.FAILED
