"""The anomaly runner over a fake store: pins, refusals and company evidence (SPA-16)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest

from spa.app import anomalies as run
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, UnconfiguredWindow
from spa.app.screening import LatestChecks, Link, Method, Outcome, Supplier
from spa.domain import anomalies as anom
from spa.domain import anomaly_cases as ac
from spa.domain import duplicates as dup
from tests.unit.domain.anomaly_builders import SEP, S, T, row, slots

TENANT = UUID("00000000-0000-0000-0000-0000000000f1")
MANIFEST = UUID("00000000-0000-0000-0000-0000000000f2")
DUP_RUN = UUID("00000000-0000-0000-0000-0000000000f3")
SOURCE = "leeds-spending"
OPEN = Gate(LocalOpenWindow(), RunMode.NORMAL)


def pins(**changes: object) -> run.Pins:
    base = run.Pins(
        manifest_id=MANIFEST,
        source=SOURCE,
        period=SEP,
        dup_run_id=DUP_RUN,
        slots=tuple(slots()),
        snapshot_digest="a" * 64,
        company_digest="b" * 64,
        company_watermark=datetime(2026, 12, 31, tzinfo=UTC),
        company_rows=2,
        rule_fingerprint=anom.fingerprint(),
    )
    return replace(base, **changes)  # type: ignore[arg-type]


@dataclass
class FakeStore:
    pinned: run.Pins | None = field(default_factory=pins)
    existing_run: UUID | None = None
    stale_at_write: bool = False
    rows: list[dup.Row] = field(default_factory=list)
    companies: dict[UUID, anom.CompanyEvidence] = field(default_factory=dict)
    reads: int = 0
    writes: list[tuple[run.Pins, list[tuple[ac.Change, UUID, ac.CaseContent | None]]]] = field(
        default_factory=list
    )

    async def pins(self, tenant_id: UUID, manifest_id: UUID) -> run.Pins | None:
        return self.pinned

    async def current(self, tenant_id: UUID, pinned: run.Pins) -> UUID | None:
        return self.existing_run

    async def inputs(self, tenant_id: UUID, pinned: run.Pins) -> run.Inputs:
        self.reads += 1
        reversals = {r.id: (dup.Reversal.NONE, None) for r in self.rows if r.amount > 0}
        return run.Inputs(tuple(self.rows), reversals, self.companies, len(self.rows))

    async def cases(self, tenant_id: UUID, source: str, period: date) -> list[ac.ExistingCase]:
        return []

    async def write(
        self,
        tenant_id: UUID,
        pinned: run.Pins,
        evaluation: anom.Evaluation,
        contents: Mapping[UUID, ac.CaseContent],
        plan: Sequence[tuple[ac.Change, UUID, ac.CaseContent | None]],
        existing: Sequence[ac.ExistingCase],
        counts: Mapping[str, int],
    ) -> UUID:
        if self.stale_at_write:
            raise run.StalePinsError
        self.writes.append((pinned, list(plan)))
        return uuid4()

    async def backlog(self, tenant_id: UUID, limit: int) -> list[UUID]:
        return [MANIFEST]


def runner(store: FakeStore, gate: Gate = OPEN, expected: str | None = None) -> run.AnomalyRunner:
    return run.AnomalyRunner(
        store, gate, anom.EXPECTED_FINGERPRINT if expected is None else expected
    )


CREDIT = row(date(2026, 9, 20), "-1200.00")


async def test_a_run_evaluates_and_writes_its_cases() -> None:
    store = FakeStore(rows=[CREDIT])
    result = await runner(store).run(TENANT, MANIFEST)
    assert result.outcome is run.Outcome.EVALUATED and result.run_id is not None
    [(_, plan)] = store.writes
    assert [(c, p) for c, p, _ in plan] == [(ac.Change.NEW, CREDIT.id)]
    assert result.counts is not None
    assert result.counts["resolved_rows"] == 1
    assert result.counts["UNMATCHED_CREDIT.FLAGGED"] == 1
    assert result.cases == {"NEW": 1}


async def test_no_current_dup_run_is_not_ready_and_writes_nothing() -> None:
    store = FakeStore(pinned=None)
    assert (await runner(store).run(TENANT, MANIFEST)).outcome is run.Outcome.NOT_READY
    assert store.reads == 0 and store.writes == []


async def test_same_pins_are_already_current() -> None:
    existing = uuid4()
    store = FakeStore(existing_run=existing)
    result = await runner(store).run(TENANT, MANIFEST)
    assert (result.outcome, result.run_id) == (run.Outcome.ALREADY_CURRENT, existing)
    assert store.reads == 0 and store.writes == []


async def test_a_new_dup_run_or_company_change_is_a_new_run() -> None:
    # The store keys runs by every pin: a changed one finds no current run and writes.
    for changed in (pins(dup_run_id=uuid4()), pins(company_digest="c" * 64)):
        store = FakeStore(pinned=changed, rows=[CREDIT])
        assert (await runner(store).run(TENANT, MANIFEST)).outcome is run.Outcome.EVALUATED
        assert store.writes[0][0] == changed


async def test_stale_pins_at_write_are_refused() -> None:
    store = FakeStore(rows=[CREDIT], stale_at_write=True)
    assert (await runner(store).run(TENANT, MANIFEST)).outcome is run.Outcome.STALE_PINS


async def test_a_closed_window_is_refused_before_reading() -> None:
    store = FakeStore(rows=[CREDIT])
    closed = Gate(UnconfiguredWindow(), RunMode.NORMAL)
    assert (await runner(store, closed).run(TENANT, MANIFEST)).outcome is run.Outcome.WINDOW_CLOSED
    assert store.reads == 0


async def test_a_changed_rule_is_rule_not_frozen() -> None:
    store = FakeStore(rows=[CREDIT])
    result = await runner(store, expected="0" * 64).run(TENANT, MANIFEST)
    assert result.outcome is run.Outcome.RULE_NOT_FROZEN and store.reads == 0


async def test_an_unknown_version_is_not_found() -> None:
    class Missing(FakeStore):
        async def pins(self, tenant_id: UUID, manifest_id: UUID) -> run.Pins | None:
            raise run.VersionNotFoundError

    assert (await runner(Missing()).run(TENANT, MANIFEST)).outcome is run.Outcome.NOT_FOUND


async def test_the_backlog_runs_each_target_once() -> None:
    store = FakeStore(rows=[CREDIT])
    results = await runner(store).backlog(TENANT, 5)
    assert [r.outcome for r in results] == [run.Outcome.EVALUATED]


async def test_a_backlog_limit_out_of_bounds_is_refused() -> None:
    with pytest.raises(ValueError, match="between 1 and 100"):
        await runner(FakeStore()).backlog(TENANT, 101)


# --- Company evidence -----------------------------------------------------------------

ACME = Supplier(S, ("Acme Widgets Ltd",))
SOLE = Supplier(T, ("Jane Smith",))
CHECK = UUID("00000000-0000-0000-0000-0000000000c1")
RECHECK = UUID("00000000-0000-0000-0000-0000000000c2")
LINK = Link(1, True, "01234567", Method.AUTO_EXACT_CURRENT, CHECK)
PROFILE = run.ProfileRow(
    CHECK, "01234567", date(2010, 1, 1), date(2026, 9, 1), "dissolved",
    datetime(2026, 12, 31, 4, 0, tzinfo=UTC),
)  # fmt: skip


def evidence(
    links: dict[UUID, Link], latest: dict[UUID, LatestChecks] | None = None
) -> dict[UUID, anom.CompanyEvidence]:
    return run.company_evidence([ACME, SOLE], links, latest or {}, {CHECK: PROFILE}, {S, T})


def test_a_linked_company_gives_its_stored_profile() -> None:
    found = evidence({S: LINK})
    assert set(found) == {S}  # the sole trader is not applicable (O-1)
    assert found[S] == anom.CompanyFact(
        "01234567", date(2010, 1, 1), date(2026, 9, 1), "dissolved",
        datetime(2026, 12, 31, 4, 0, tzinfo=UTC), "AUTO_EXACT_CURRENT", 1, CHECK,
    )  # fmt: skip


def test_an_unlinked_company_is_not_linked() -> None:
    assert evidence({}) == {S: anom.Gap.COMPANY_NOT_LINKED}


@pytest.mark.parametrize("failed", [Outcome.CH_UNAVAILABLE, Outcome.NOT_FOUND])
def test_a_failed_recheck_maps_to_unreliable_evidence(failed: Outcome) -> None:
    latest = {S: LatestChecks(failed, None, False, {"01234567": (RECHECK, failed)})}
    assert evidence({S: LINK}, latest) == {S: anom.Gap.COMPANY_EVIDENCE_UNRELIABLE}


def test_only_target_suppliers_are_read() -> None:
    found = run.company_evidence([ACME], {S: LINK}, {}, {CHECK: PROFILE}, set())
    assert found == {}
