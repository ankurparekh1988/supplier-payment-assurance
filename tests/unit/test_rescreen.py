"""Re-screening (SPA-18 AC2): a newer list changes results, a replay adds nothing."""

from collections.abc import Awaitable, Callable
from datetime import date
from uuid import UUID

import pytest

from spa.adapters.uksl import parse_file
from spa.app.sanctions import (
    LatestResult,
    ListLoader,
    Paid,
    PlannedHit,
    RunRecord,
    Screener,
    ScreeningStore,
    SupersededRunError,
)
from spa.domain.sanctions import Agreement, Corroboration, Result
from tests.unit.test_company_resolution import TENANT_A, yes
from tests.unit.test_direct_screening import NOW, World
from tests.unit.uksl_xml import Designation, ListFile

OLD = ListFile("28/12/2026", [Designation("SYN1", ("SYNTHETIC SANCTIONED TRADING",))])
# The same entry with a new alias, plus a new designation.
NEW = ListFile(
    "30/12/2026",
    [
        Designation("SYN1", ("SYNTHETIC SANCTIONED TRADING", "SYNTHETIC TRADING GROUP")),
        Designation("SYN2", ("NORTHERN PAVING SYNTHETIC",)),
    ],
)


async def test_replaying_a_run_on_the_same_list_adds_no_case_or_hit() -> None:
    world = World()
    world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    await world.load(OLD)
    first = await world.screen()
    again = await world.screen()
    assert (first.new_cases, first.new_hits) == (1, 1)
    assert (again.new_cases, again.new_hits, again.moved) == (0, 0, 0)
    assert len(world.screening.cases[TENANT_A]) == 1 and len(world.screening.hits[TENANT_A]) == 1
    assert len(world.screening.runs[TENANT_A]) == 2  # each run is its own record


async def test_a_newer_list_changes_the_result_and_keeps_the_earlier_hit() -> None:
    world = World()
    trading = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    paving = world.companies.add(TENANT_A, "Northern Paving Synthetic Ltd")
    await world.load(OLD)
    before = await world.screen()
    assert {r.supplier_id: r.result for r in before.results} == {
        trading: Result.POSSIBLE, paving: Result.NOT_SCREENED,
    }  # fmt: skip
    old_hit = world.screening.hits[TENANT_A][0]
    await world.load(NEW)
    after = await world.screen()
    assert {r.supplier_id: r.result for r in after.results} == {
        trading: Result.POSSIBLE, paving: Result.POSSIBLE,
    }  # fmt: skip
    assert after.new_cases == 1  # paving's
    hits = world.screening.hits[TENANT_A]
    assert old_hit in hits  # the earlier evidence version is kept
    # Trading's case gains this list's hit; its evidence is unchanged, so the head stays.
    trading_case = next(c for c in world.screening.cases[TENANT_A].values()
                        if c.supplier_id == trading)  # fmt: skip
    assert [h.list_id for h in hits if h.case_id == trading_case.case_id] == [
        old_hit.list_id, world.lists.versions[1].list_id,
    ]  # fmt: skip
    assert (trading_case.head, trading_case.version) == (old_hit.hit_id, 1)


async def test_changed_evidence_moves_the_head_and_reopens_the_case() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    await world.load(OLD)
    await world.screen()
    [case] = world.screening.cases[TENANT_A].values()
    case.status = "FALSE_POSITIVE"  # a reviewer's decision (PR 3)
    redesignated = ListFile(
        "30/12/2026",
        [Designation("SYN1", ("SYNTHETIC SANCTIONED TRADING",), designated="15/06/2023")],
    )
    await world.load(redesignated)
    summary = await world.screen()
    assert (summary.new_cases, summary.new_hits, summary.moved) == (0, 1, 1)
    assert (case.version, case.status) == (2, "OPEN")
    assert case.head == world.screening.hits[TENANT_A][-1].hit_id
    assert len(world.screening.hits[TENANT_A]) == 2
    assert next(r for r in summary.results if r.supplier_id == supplier).result is Result.POSSIBLE


async def test_new_evidence_on_the_same_list_moves_the_head_and_a_replay_adds_nothing() -> None:
    from tests.unit.test_company_resolution import yes
    from tests.unit.uksl_xml import sample

    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    world.registry.company("01234567", "SYNTHETIC SANCTIONED TRADING LIMITED")
    await world.load(sample())
    await world.screen()
    [case] = world.screening.cases[TENANT_A].values()
    first = case.head
    # A confirmed link whose number the entry lists: the same list now gives a strong hit.
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    linked = await world.screen()
    assert (linked.new_hits, linked.moved) == (1, 1)
    assert (case.version, world.screening.hits[TENANT_A][-1].result) == (2, "STRONG")
    again = await world.screen()
    assert (again.new_hits, again.moved) == (0, 0)
    # Unlinked, the evidence is the first hit's again: the head moves back to it.
    await world.resolver.unlink(TENANT_A, supplier)
    unlinked = await world.screen()
    assert (unlinked.new_hits, unlinked.moved, case.version) == (1, 1, 3)
    assert world.screening.hits[TENANT_A][-1].digest == next(
        h.digest for h in world.screening.hits[TENANT_A] if h.hit_id == first
    )


async def test_a_different_agreeing_number_moves_the_case_once_and_keeps_the_first() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    for number in ("01234567", "07654321"):
        world.registry.company(number, "SYNTHETIC SANCTIONED TRADING LIMITED")
    listed = Designation(
        "SYN1", ("SYNTHETIC SANCTIONED TRADING",), registration_numbers=("01234567", "07654321")
    )
    await world.load(ListFile("28/12/2026", [listed]))
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    await world.screen()
    [case] = world.screening.cases[TENANT_A].values()
    await world.resolver.verify(TENANT_A, supplier, "07654321", yes)
    moved = await world.screen()
    assert (moved.new_hits, moved.moved, case.version) == (1, 1, 2)
    again = await world.screen()
    assert (again.new_hits, again.moved, case.version) == (0, 0, 2)
    hits = world.screening.hits[TENANT_A]
    assert [(h.result, h.agreed) for h in hits] == [
        ("STRONG", (Agreement(Corroboration.COMPANY_NUMBER, "01234567"),)),
        ("STRONG", (Agreement(Corroboration.COMPANY_NUMBER, "07654321"),)),
    ]  # the earlier evidence stays
    assert case.head == hits[1].hit_id


class Paused:
    """A screening store that lets something else happen just before a run publishes."""

    def __init__(self, inner: ScreeningStore, meanwhile: Callable[[], Awaitable[None]]) -> None:
        self._inner = inner
        self._meanwhile = meanwhile

    async def write_run(self, tenant_id: UUID, record: RunRecord) -> list[PlannedHit]:
        await self._meanwhile()
        return await self._inner.write_run(tenant_id, record)

    async def latest_results(self, tenant_id: UUID) -> dict[UUID, LatestResult]:
        return await self._inner.latest_results(tenant_id)

    async def paid_since(self, tenant_id: UUID, supplier_id: UUID, since: date) -> Paid:
        return await self._inner.paid_since(tenant_id, supplier_id, since)


REDESIGNATED = ListFile(
    "30/12/2026", [Designation("SYN1", ("SYNTHETIC SANCTIONED TRADING",), designated="15/06/2023")]
)


@pytest.mark.parametrize("replaced", ["valid", "failed"])
async def test_a_run_against_a_superseded_list_publishes_nothing(replaced: str) -> None:
    world = World()
    world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    await world.load(OLD)
    await world.screen()
    [case] = world.screening.cases[TENANT_A].values()

    async def meanwhile() -> None:
        if replaced == "valid":
            await world.load(REDESIGNATED)
            await world.screen()  # the newer list's run moves the case
        else:
            await ListLoader(world.lists, parse_file).load(b"<not a list", None)

    stale = Screener(
        world.lists, Paused(world.screening, meanwhile), world.companies, world.resolver,
        lambda: NOW,
    )  # fmt: skip
    with pytest.raises(SupersededRunError):
        await stale.screen(TENANT_A, None)
    runs, hits = world.screening.runs[TENANT_A], world.screening.hits[TENANT_A]
    if replaced == "valid":
        assert (len(runs), len(hits), case.version, case.head) == (2, 2, 2, hits[1].hit_id)
    else:
        assert (len(runs), len(hits), case.version, case.head) == (1, 1, 1, hits[0].hit_id)
