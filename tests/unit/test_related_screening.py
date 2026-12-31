"""Officer and PSC screening (SPA-19 AC1): person and company corroboration, one hop.

Every name here is a labelled synthetic person or company; nothing comes from a register.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from uuid import UUID

import pytest

from spa.app.sanctions import RelatedParties, RelatedParty
from spa.app.screening import CheckState, LookupFailedError, Pending, Reason
from spa.domain.sanctions import (
    OFFICER,
    PSC,
    RULE,
    Agreement,
    Corroboration,
    Entry,
    EntryKind,
    Hit,
    HitResult,
    Index,
    Relationship,
    Result,
    Subject,
)
from tests.unit.test_company_resolution import TENANT_A, profile, seed_link, yes
from tests.unit.test_direct_screening import World, result_of
from tests.unit.uksl_xml import Designation, ListFile

PERSON = Entry(
    "SYN9001", EntryKind.INDIVIDUAL, "Synthetic Regime", date(2022, 3, 1),
    ("Synthetic Listed Person",), birth_months=("1970-05",), nationalities=("Syntheticland",),
)  # fmt: skip
COMPANY = Entry(
    "SYN9002", EntryKind.ENTITY, "Synthetic Regime", date(2022, 3, 1),
    ("SYNTHETIC EMBARGO HOLDINGS LIMITED",), registration_numbers=("07654321",),
)  # fmt: skip


def person(**kw: object) -> Subject:
    return Subject("k", ("SYNTHETIC, Listed Person",), kind=OFFICER, person=True, **kw)  # type: ignore[arg-type]


# Rule level ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        (person(birth_month="1970-05"), (Agreement(Corroboration.BIRTH_MONTH, "1970-05"),)),
        (person(nationality="SYNTHETICLAND "),
         (Agreement(Corroboration.NATIONALITY, "syntheticland"),)),
        (person(birth_month="1971-05", nationality="Elsewhere"), ()),  # disagreement: no effect
        (person(), ()),  # name only
    ],
)  # fmt: skip
def test_a_listed_individual_is_corroborated_by_birth_month_or_nationality(
    subject: Subject, expected: tuple[Agreement, ...]
) -> None:
    [hit] = Index([PERSON]).screen(subject)
    assert hit.agreed == expected
    assert hit.result is (HitResult.STRONG if expected else HitResult.POSSIBLE)


def test_person_details_never_corroborate_an_entity_and_company_ones_never_a_person() -> None:
    listed = Entry(
        "SYN9003", EntryKind.ENTITY, "Synthetic Regime", None, ("Synthetic Listed Person",),
        birth_months=("1970-05",), registration_numbers=("01234567",),
    )  # fmt: skip
    [hit] = Index([listed]).screen(person(birth_month="1970-05", company_number="01234567"))
    assert hit.result is HitResult.POSSIBLE
    corporate = Subject("k", ("Synthetic Listed Person",), "01234567", kind=PSC)
    [hit] = Index([PERSON]).screen(corporate)
    assert hit.result is HitResult.POSSIBLE


def test_a_related_hit_keeps_its_subject_and_relationship_in_its_evidence() -> None:
    role = Relationship("director", (), date(2020, 1, 6))
    [hit] = Index([PERSON]).screen(person(relationship=role))
    assert (hit.subject_kind, hit.subject_key, hit.relationship) == (OFFICER, "k", role)
    [moved] = Index([PERSON]).screen(person(relationship=Relationship("secretary", (), None)))
    assert moved.digest() != hit.digest()


def test_a_supplier_hit_digest_is_unchanged_by_related_screening() -> None:
    [hit] = Index([COMPANY]).screen(Subject("s", ("Synthetic Embargo Holdings Ltd",)))
    evidence = {
        "rule": RULE, "unique_id": "SYN9002", "kind": "ENTITY", "regime": "Synthetic Regime",
        "designated_on": "2022-03-01", "subject_form": "Synthetic Embargo Holdings Ltd",
        "matched_form": "SYNTHETIC EMBARGO HOLDINGS LIMITED", "score": 100.0, "agreed": [],
    }  # fmt: skip
    payload = json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode("utf-8")
    assert hit.digest() == hashlib.sha256(payload).hexdigest()
    assert isinstance(hit, Hit)


# Through the screener -----------------------------------------------------------------

LISTED = ListFile(
    "28/12/2026",
    [
        Designation("SYN0001", ("NORTHERN PAVING SYNTHETIC",)),
        Designation("SYN9001", ("Synthetic Listed Person",), kind="Individual",
                    dobs=("01/05/1970",), nationalities=("Syntheticland",)),
        Designation("SYN9002", ("SYNTHETIC EMBARGO HOLDINGS LIMITED",),
                    registration_numbers=("07654321",)),
    ],
)  # fmt: skip
DIRECTOR = RelatedParty(
    "OFFICER", "01234567:officer:syn-1", ("SYNTHETIC, Listed Person",), "director", True,
    source_date=date(2020, 1, 6), birth_month="1970-05", nationality="British",
)  # fmt: skip
OWNER = RelatedParty(
    "PSC", "01234567:psc:syn-2", ("SYNTHETIC EMBARGO HOLDINGS LIMITED",),
    "corporate-entity-person-with-significant-control", False,
    band=("ownership-of-shares-75-to-100-percent",), source_date=date(2021, 4, 6),
    company_number="07654321",
)  # fmt: skip
CLEAN = RelatedParty("OFFICER", "01234567:officer:syn-3", ("UNRELATED, Person",), "secretary",
                     True, birth_month="1980-01", nationality="British")  # fmt: skip


@dataclass
class Related:
    """A related-party register double: parties or a failure per company number."""

    answers: dict[str, RelatedParties | Reason] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    async def related(self, number: str, supplier: UUID) -> RelatedParties:
        self.calls.append(number)
        answer = self.answers[number]
        if isinstance(answer, Reason):
            raise LookupFailedError(answer)
        return answer


async def linked_world(name: str, answer: RelatedParties | Reason) -> tuple[World, UUID, Related]:
    related = Related({"01234567": answer})
    world = World(related=related)
    supplier = world.companies.add(TENANT_A, name)
    world.registry.company("01234567", name.upper().replace(" LTD", " LIMITED"))
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    await world.load(LISTED)
    return world, supplier, related


async def test_officer_and_psc_hits_open_cases_under_their_own_subjects() -> None:
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((DIRECTOR, OWNER, CLEAN), False)
    )
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert found.related == (CheckState.COMPLETE, None)
    assert found.result is Result.STRONG  # the director's birth month agrees
    hits = {h.subject_kind: h for h in found.hits}
    assert set(hits) == {"OFFICER", "PSC"}  # the clean officer leaves nothing
    officer, owner = hits["OFFICER"], hits["PSC"]
    assert (officer.entry.unique_id, officer.result) == ("SYN9001", HitResult.STRONG)
    assert officer.agreed == (Agreement(Corroboration.BIRTH_MONTH, "1970-05"),)
    assert officer.relationship == Relationship("director", (), date(2020, 1, 6))
    assert (owner.entry.unique_id, owner.result) == ("SYN9002", HitResult.STRONG)
    assert owner.relationship is not None
    assert owner.relationship.band == ("ownership-of-shares-75-to-100-percent",)
    assert summary.new_cases == 2
    assert {c.subject_kind for c in world.screening.cases[TENANT_A].values()} == {"OFFICER", "PSC"}


async def test_a_name_only_related_hit_is_possible() -> None:
    nameless = RelatedParty("PSC", "01234567:psc:syn-4", ("Mr Listed Person Synthetic",),
                            "individual-person-with-significant-control", True)  # fmt: skip
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((nameless,), False)
    )
    found = result_of(await world.screen(), supplier)
    [hit] = found.hits
    assert (hit.subject_kind, hit.result, found.result) == (
        "PSC", HitResult.POSSIBLE, Result.POSSIBLE,
    )  # fmt: skip


async def test_a_complete_clean_company_is_no_match_and_leaves_nothing_pending() -> None:
    world, supplier, related = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((CLEAN,), False)
    )
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert (found.result, found.hits) == (Result.NO_MATCH, ())
    assert (found.direct[0], found.identity[0], found.related[0]) == (CheckState.COMPLETE,) * 3
    assert related.calls == ["01234567"]
    assert await world.screener.pending(TENANT_A) == []
    assert TENANT_A not in world.screening.cases or not world.screening.cases[TENANT_A]


async def test_incomplete_related_evidence_is_not_screened_and_keeps_its_hits() -> None:
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((DIRECTOR,), True)
    )
    found = result_of(await world.screen(), supplier)
    assert found.related == (CheckState.NOT_SCREENED, Reason.CH_INCOMPLETE)
    assert found.result is Result.STRONG and len(found.hits) == 1
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, Reason.CH_INCOMPLETE)]


@pytest.mark.parametrize(
    "reason", [Reason.CH_UNAVAILABLE, Reason.CH_RATE_LIMITED, Reason.NO_KEY, Reason.CH_INCOMPLETE]
)
async def test_a_failed_related_call_is_not_screened_opens_no_case_and_is_pending(
    reason: Reason,
) -> None:
    world, supplier, _ = await linked_world("Leeds Synthetic Supplies Ltd", reason)
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert (found.result, found.related) == (Result.NOT_SCREENED, (CheckState.NOT_SCREENED, reason))
    assert summary.new_cases == 0
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, reason)]


async def test_no_related_register_is_no_key() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Leeds Synthetic Supplies Ltd")
    world.registry.company("01234567", "LEEDS SYNTHETIC SUPPLIES LIMITED")
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    await world.load(LISTED)
    found = result_of(await world.screen(), supplier)
    assert found.related == (CheckState.NOT_SCREENED, Reason.NO_KEY)


async def test_non_company_suppliers_are_no_match_without_any_related_call() -> None:
    related = Related()  # any call would fail the test with a KeyError
    world = World(related=related)
    plain = world.companies.add(TENANT_A, "J Smith")
    kept = world.companies.add(TENANT_A, "Synthetic Trading")
    await seed_link(world.companies, kept, profile("01234567", "SYNTHETIC TRADING LIMITED"))
    await world.load(LISTED)
    summary = await world.screen()
    for supplier in (plain, kept):
        found = result_of(summary, supplier)
        assert (found.result, found.related) == (
            Result.NO_MATCH, (CheckState.NOT_APPLICABLE, None),
        )  # fmt: skip
    assert related.calls == []
    assert await world.screener.pending(TENANT_A) == []


async def test_an_unverified_company_is_not_called_and_its_related_check_waits() -> None:
    related = Related()
    world = World(related=related)
    supplier = world.companies.add(TENANT_A, "Leeds Synthetic Supplies Ltd")
    await world.load(LISTED)
    found = result_of(await world.screen(), supplier)
    assert found.related == (CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED)
    assert found.result is Result.NOT_SCREENED and related.calls == []


async def test_no_active_list_makes_no_related_call() -> None:
    related = Related()
    world = World(related=related)
    supplier = world.companies.add(TENANT_A, "Leeds Synthetic Supplies Ltd")
    world.registry.company("01234567", "LEEDS SYNTHETIC SUPPLIES LIMITED")
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    found = result_of(await world.screen(), supplier)
    assert found.related == (CheckState.NOT_SCREENED, Reason.NO_ACTIVE_LIST)
    assert related.calls == []


async def test_related_checks_are_pending_until_run_against_the_current_link() -> None:
    related = Related({"01234567": RelatedParties((CLEAN,), False),
                       "07654321": RelatedParties((CLEAN,), False)})  # fmt: skip
    world = World(related=related)
    supplier = world.companies.add(TENANT_A, "Leeds Synthetic Supplies Ltd")
    for number in ("01234567", "07654321"):
        world.registry.company(number, "LEEDS SYNTHETIC SUPPLIES LIMITED")
    await world.load(LISTED)
    await world.screen()  # unverified: related waits on identity
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, Reason.RELATED_NOT_RUN)]
    await world.screen()
    assert await world.screener.pending(TENANT_A) == []
    # Linked to another company since: its officers and PSCs haven't been screened.
    await world.resolver.verify(TENANT_A, supplier, "07654321", yes)
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, Reason.RELATED_NOT_RUN)]


async def test_another_tenants_related_hits_stay_in_that_tenant() -> None:
    from tests.unit.test_company_resolution import TENANT_B

    world, _, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((DIRECTOR,), False)
    )
    await world.screen()
    assert world.screening.cases[TENANT_A] and not world.screening.cases.get(TENANT_B)


# A failed read keeps what came before it -------------------------------------------


@pytest.mark.parametrize("reason", [Reason.CH_RATE_LIMITED, Reason.CH_UNAVAILABLE])
async def test_a_match_read_before_a_failure_keeps_its_case_and_the_reason(
    reason: Reason,
) -> None:
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((DIRECTOR,), True, reason)
    )
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert found.related == (CheckState.NOT_SCREENED, reason)
    assert found.result is Result.STRONG and summary.new_cases == 1
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, reason)]


async def test_a_failure_with_nothing_read_opens_no_case() -> None:
    world, supplier, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((), True, Reason.CH_UNAVAILABLE)
    )
    summary = await world.screen()
    assert result_of(summary, supplier).result is Result.NOT_SCREENED
    assert summary.new_cases == 0


# One read per company per run -------------------------------------------------------


def _shared_register(psc_status: int | None = None) -> tuple[object, list[str]]:
    from tests.unit.test_companies_house_related import (
        OFFICERS,
        PSCS,
        STATEMENTS,
        individual,
        officer,
        page,
        register,
    )  # fmt: skip

    listed = officer(1, name="SYNTHETIC, Listed Person")
    unrelated = page([individual(name="Unrelated Person", name_elements={})])
    return register({
        (OFFICERS, 0): page([listed]),
        (PSCS, 0): psc_status if psc_status is not None else unrelated,
        (STATEMENTS, 0): page([]),
    })  # fmt: skip


async def _two_suppliers_on_one_company(
    psc_status: int | None,
) -> tuple[World, list[UUID], list[str]]:
    from tests.unit.test_companies_house_replay import client

    transport, seen = _shared_register(psc_status)
    world = World(related=client(transport))  # type: ignore[arg-type]
    names = ("Leeds Synthetic Supplies Ltd", "Leeds Synthetic Supplies Limited")
    suppliers = [world.companies.add(TENANT_A, n) for n in names]
    world.registry.company("01234567", "LEEDS SYNTHETIC SUPPLIES LIMITED")
    for supplier in suppliers:
        await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    await world.load(LISTED)
    return world, suppliers, seen


async def test_two_suppliers_on_one_company_share_one_read_and_keep_their_own_cases() -> None:
    world, suppliers, seen = await _two_suppliers_on_one_company(None)
    summary = await world.screen()
    assert len(seen) == 3  # officers, PSCs and statements, once
    for supplier in suppliers:
        found = result_of(summary, supplier)
        assert found.related == (CheckState.COMPLETE, None)
        assert [h.subject_kind for h in found.hits] == ["OFFICER"]
    assert summary.new_cases == 2  # each supplier's own case
    await world.screen()
    assert len(seen) == 6  # a new run reads again


async def test_a_failed_company_read_is_shared_too() -> None:
    world, suppliers, seen = await _two_suppliers_on_one_company(502)
    summary = await world.screen()
    assert len(seen) == 2  # officers, then the failed PSC read, once
    for supplier in suppliers:
        found = result_of(summary, supplier)
        assert found.related == (CheckState.NOT_SCREENED, Reason.CH_UNAVAILABLE)
        assert [h.subject_kind for h in found.hits] == ["OFFICER"]


async def test_a_repeated_party_plans_one_case_not_two() -> None:
    world, _, _ = await linked_world(
        "Leeds Synthetic Supplies Ltd", RelatedParties((DIRECTOR, DIRECTOR), False)
    )
    summary = await world.screen()
    assert (summary.new_cases, summary.new_hits) == (1, 1)
