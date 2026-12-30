"""SPA-20 AC2: what reaches the compliance queue, and what alone clears a supplier.

Strong and Possible hits open cases; a check that wasn't screened opens none and never
clears. A non-company supplier with a clean direct check is NO_MATCH whether or not it
keeps an old link, and its officers and PSCs are never asked for.
"""

import pytest

from spa.app.sanctions import RelatedParties
from spa.app.screening import CheckState, Reason
from spa.domain.sanctions import Result
from tests.unit.test_company_resolution import TENANT_A, profile, seed_link
from tests.unit.test_direct_screening import World, result_of
from tests.unit.test_related_screening import CLEAN, DIRECTOR, LISTED, Related, linked_world


def queued(world: World) -> set[str]:
    return {c.unique_id for c in world.screening.cases.get(TENANT_A, {}).values()}


async def test_strong_and_possible_hits_are_queued() -> None:
    world, supplier, _ = await linked_world(
        "Northern Paving Synthetic Ltd", RelatedParties((DIRECTOR,), False)
    )
    found = result_of(await world.screen(), supplier)
    assert {h.result.value for h in found.hits} == {"STRONG", "POSSIBLE"}
    assert queued(world) == {"SYN0001", "SYN9001"}  # the supplier's name and the director
    assert all(c.status == "OPEN" for c in world.screening.cases[TENANT_A].values())


@pytest.mark.parametrize("reason", [Reason.CH_UNAVAILABLE, Reason.CH_INCOMPLETE])
async def test_a_check_not_screened_alone_opens_no_case_and_never_clears(reason: Reason) -> None:
    world, supplier, _ = await linked_world("Leeds Synthetic Supplies Ltd", reason)
    found = result_of(await world.screen(), supplier)
    assert found.result is Result.NOT_SCREENED and found.hits == ()
    assert queued(world) == set()


@pytest.mark.parametrize("keeps_old_link", [False, True])
async def test_a_non_company_supplier_with_a_clean_direct_check_is_no_match(
    keeps_old_link: bool,
) -> None:
    # Any related read fails: it must never be made.
    related = Related({"01234567": Reason.CH_UNAVAILABLE})
    world = World(related=related)
    supplier = world.companies.add(TENANT_A, "Leeds Synthetic Parish Council")
    if keeps_old_link:
        await seed_link(world.companies, supplier, profile("01234567", "SYNTHETIC LIMITED"))
    await world.load(LISTED)
    found = result_of(await world.screen(), supplier)
    assert (found.result, found.hits) == (Result.NO_MATCH, ())
    assert found.identity == found.related == (CheckState.NOT_APPLICABLE, None)
    assert related.calls == [] and queued(world) == set()


async def test_only_every_applicable_check_complete_with_no_hit_clears() -> None:
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((CLEAN,), False)
    )
    assert result_of(await world.screen(), supplier).result is Result.NO_MATCH
    # The same supplier with its related read incomplete is not cleared.
    later, again, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((CLEAN,), True)
    )
    assert result_of(await later.screen(), again).result is Result.NOT_SCREENED
