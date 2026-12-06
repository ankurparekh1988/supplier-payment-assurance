"""The case build use case against a fake store: outcomes, refusals and fencing."""

from collections.abc import Sequence
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from spa.app.cases import (
    BuildFencedError,
    BuildInProgressError,
    BuildOutcome,
    BuildStart,
    CaseBuilder,
    HeadBuild,
    PlanStaleError,
    SourceChangedError,
)
from spa.app.ingest import CommitUnknownError
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from spa.domain.case_plan import TargetIdentity
from spa.domain.cases import FlagIn, PaymentIn, RunIn
from tests.unit.domain.case_builders import SEPT, SOURCE, flag, manifest_of, pay, run_in

TENANT = UUID("00000000-0000-4000-8000-0000000000aa")
GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)


class FakeStore:
    """One September run with a three-copy chain; records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.a, self.b, self.c = (pay(SEPT + timedelta(days=d)) for d in (2, 5, 8))
        self.run = run_in()
        self.flags = [flag(self.a, self.b), flag(self.b, self.c)]
        self.target = TargetIdentity(
            SOURCE, SEPT, "CURRENT_RESOLVED", manifest_of(SEPT), "f", self.run.run_id
        )
        self.head_build: HeadBuild | None = None
        self.fail_start: Exception | None = None
        self.fail_publish: Exception | None = None
        self.receipted: set[int] = set()
        self.started: BuildStart | None = None

    async def targets(self, tenant_id: UUID, limit: int) -> list[TargetIdentity]:
        self.calls.append("targets")
        return [self.target]

    async def head(self, tenant_id: UUID) -> HeadBuild | None:
        self.calls.append("head")
        return self.head_build

    async def runs(
        self, tenant_id: UUID, run_ids: Sequence[UUID]
    ) -> tuple[list[RunIn], list[FlagIn]]:
        self.calls.append("runs")
        return [self.run], list(self.flags)

    async def payments(self, tenant_id: UUID, ids: Sequence[UUID]) -> dict[UUID, PaymentIn]:
        self.calls.append("payments")
        everyone = {p.row.id: p for p in (self.a, self.b, self.c)}
        return {i: everyone[i] for i in ids}

    async def credit_owners(
        self, tenant_id: UUID, run_ids: Sequence[UUID], credit_ids: Sequence[UUID]
    ) -> dict[UUID, set[UUID]]:
        self.calls.append("credit_owners")
        return {}

    async def open_cases(self, tenant_id: UUID, limit: int) -> list[cp.OpenCase]:
        self.calls.append("open_cases")
        return []

    async def decided(
        self, tenant_id: UUID, payment_ids: Sequence[UUID], per_payment_limit: int
    ) -> list[cp.DecidedRevision]:
        self.calls.append("decided")
        return []

    async def start(self, tenant_id: UUID, start: BuildStart) -> None:
        self.calls.append("start")
        if self.fail_start:
            raise self.fail_start
        self.started = start

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        self.calls.append(f"publish:{batch.batch_no}")
        if self.fail_publish:
            raise self.fail_publish
        self.receipted.add(batch.batch_no)

    async def seal(self, tenant_id: UUID, build_id: UUID, **seal: Any) -> None:
        self.calls.append("seal")

    async def receipted_batches(self, tenant_id: UUID, build_id: UUID) -> set[int]:
        self.calls.append("receipted")
        return set(self.receipted)


def writes(store: FakeStore) -> list[str]:
    return [c for c in store.calls if c in ("start", "seal") or c.startswith("publish")]


async def test_a_first_build_starts_publishes_and_seals() -> None:
    store = FakeStore()
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.SEALED
    assert writes(store) == ["start", "publish:1", "seal"]
    assert store.started is not None and store.started.generation == 1
    assert result.counts["projections"] == 1


async def test_a_sealed_current_head_with_the_same_targets_is_already_built() -> None:
    store = FakeStore()
    digest = cp.target_digest([store.target])
    store.head_build = HeadBuild(
        UUID(int=1), 4, sealed=True, in_progress=False, target_digest=digest
    )
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.ALREADY_BUILT and writes(store) == []


async def test_an_unsealed_head_in_its_deadline_is_in_progress_and_writes_nothing() -> None:
    store = FakeStore()
    store.head_build = HeadBuild(UUID(int=1), 4, sealed=False, in_progress=True, target_digest="0")
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.BUILD_IN_PROGRESS and writes(store) == []


async def test_an_abandoned_head_is_fenced_by_the_next_generation() -> None:
    store = FakeStore()
    store.head_build = HeadBuild(UUID(int=1), 4, sealed=False, in_progress=False, target_digest="0")
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.SEALED
    assert store.started is not None and store.started.generation == 5


@pytest.mark.parametrize(
    ("caps", "reason"),
    [(cp.CaseCaps(targets=0), "TARGETS"), (cp.CaseCaps(flags=1), "FLAGS")],
)
async def test_caps_refuse_before_any_write(caps: cp.CaseCaps, reason: str) -> None:
    store = FakeStore()
    result = await CaseBuilder(store, GATE, caps).run(TENANT)
    assert (result.outcome, result.reason) == (BuildOutcome.CAP_EXCEEDED, reason)
    assert writes(store) == []


async def test_an_invariant_refuses_before_any_write() -> None:
    store = FakeStore()
    store.flags = [flag(store.a, store.b, status=dup.Reversal.INCOMPLETE)]
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert (result.outcome, result.reason) == (BuildOutcome.INVARIANT_FAILED, "FLAG_STATUS")
    assert writes(store) == []


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (PlanStaleError(), BuildOutcome.PLAN_STALE),
        (SourceChangedError(), BuildOutcome.SOURCE_CHANGED),
        (BuildInProgressError(), BuildOutcome.BUILD_IN_PROGRESS),
    ],
)
async def test_a_start_refusal_is_reported_and_nothing_is_published(
    error: Exception, outcome: BuildOutcome
) -> None:
    store = FakeStore()
    store.fail_start = error
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is outcome and writes(store) == ["start"]


async def test_a_fenced_batch_stops_without_a_seal_or_a_retry() -> None:
    store = FakeStore()
    store.fail_publish = BuildFencedError("DEADLINE")
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.DEADLINE
    assert writes(store) == ["start", "publish:1"]


async def test_an_unknown_batch_commit_is_read_back_once() -> None:
    store = FakeStore()
    store.fail_publish = CommitUnknownError()
    result = await CaseBuilder(store, GATE).run(TENANT)
    assert result.outcome is BuildOutcome.COMMIT_UNKNOWN
    assert store.calls.count("receipted") == 1 and "seal" not in store.calls


async def test_the_compute_budget_is_checked_before_start() -> None:
    store = FakeStore()
    ticks = iter([0.0, 1000.0])
    result = await CaseBuilder(store, GATE, clock=lambda: next(ticks)).run(TENANT)
    assert result.outcome is BuildOutcome.DEADLINE and writes(store) == []
