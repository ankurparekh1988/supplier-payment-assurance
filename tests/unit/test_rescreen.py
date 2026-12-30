"""Re-screening (SPA-18 AC2): a newer list changes results, a replay adds nothing."""

from spa.domain.sanctions import Result
from tests.unit.test_company_resolution import TENANT_A
from tests.unit.test_direct_screening import World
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
