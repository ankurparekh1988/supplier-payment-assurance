"""Direct screening (SPA-18 AC1): threshold, corroboration, results, cases and pending."""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from spa.adapters.uksl import parse_file
from spa.app.sanctions import ListLoader, RelatedRegistry, RunSummary, Screener
from spa.app.screening import CheckState, Pending, Reason, SupplierNotFoundError
from spa.domain.sanctions import (
    EXPECTED_FINGERPRINT,
    RULE,
    Agreement,
    Corroboration,
    Entry,
    EntryKind,
    Hit,
    HitResult,
    Index,
    Result,
    Subject,
    fingerprint,
    overall,
)
from spa.domain.sanctions import score as sanctions_score
from spa.domain.screening import qualifies, score
from tests.unit.sanction_memory import MemorySanctionStore, MemoryScreeningStore
from tests.unit.test_company_resolution import (
    TENANT_A,
    TENANT_B,
    MemoryStore,
    Registry,
    profile,
    resolver,
    seed_link,
    yes,
)
from tests.unit.uksl_xml import Designation, ListFile, sample

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


def entry(unique_id: str, *names: str, **kw: object) -> Entry:
    return Entry(unique_id, EntryKind.ENTITY, "Synthetic Regime", date(2022, 3, 1), names, **kw)  # type: ignore[arg-type]


# Rule level ---------------------------------------------------------------------------


def test_the_threshold_is_inclusive_at_85_and_scores_match_the_rule() -> None:
    at, below = "Abcdefghijklmnopqxyz", "Abcdefghijklmnopqrstuv1234"
    assert score("Abcdefghijklmnopqrst", at) == 85.0
    assert score("Abcdefghijklmnopqrstuvwxyz", below) < 85
    assert qualifies(85.0) and not qualifies(84.99)
    [hit] = Index([entry("SYN1", at)]).screen(Subject("s", ("Abcdefghijklmnopqrst",)))
    assert (hit.entry.unique_id, hit.score) == ("SYN1", 85.0)
    assert not Index([entry("SYN2", below)]).screen(Subject("s", ("Abcdefghijklmnopqrstuvwxyz",)))


def test_a_name_hit_without_identifiers_is_possible() -> None:
    [hit] = Index([entry("SYN1", "SYNTHETIC SANCTIONED TRADING LIMITED")]).screen(
        Subject("s", ("Synthetic Sanctioned Trading Ltd",))
    )
    assert (hit.score, hit.corroboration, hit.result) == (100.0, (), HitResult.POSSIBLE)


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        (Subject("s", ("Synthetic Trading Ltd",), "1234567"), (Corroboration.COMPANY_NUMBER,)),
        (Subject("s", ("Synthetic Trading Ltd",), None, "zz11zz"), (Corroboration.POSTCODE,)),
        (Subject("s", ("Synthetic Trading Ltd",), "01234567", "ZZ1 1ZZ"),
         (Corroboration.COMPANY_NUMBER, Corroboration.POSTCODE)),
        # Disagreeing identifiers never weaken the name hit.
        (Subject("s", ("Synthetic Trading Ltd",), "07654321", "LS1 1AA"), ()),
    ],
)  # fmt: skip
def test_either_company_identifier_makes_a_hit_strong(
    subject: Subject, expected: tuple[Corroboration, ...]
) -> None:
    listed = entry(
        "SYN1", "SYNTHETIC TRADING LIMITED", registration_numbers=("0123 4567",),
        postcodes=("ZZ1 1ZZ",),
    )  # fmt: skip
    [hit] = Index([listed]).screen(subject)
    assert hit.corroboration == expected
    assert hit.result is (HitResult.STRONG if expected else HitResult.POSSIBLE)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(EntryKind.ENTITY, HitResult.STRONG), (EntryKind.INDIVIDUAL, HitResult.POSSIBLE),
     (EntryKind.SHIP, HitResult.POSSIBLE)],
)  # fmt: skip
def test_only_a_listed_entity_is_corroborated_by_company_identifiers(
    kind: EntryKind, expected: HitResult
) -> None:
    listed = Entry(
        "SYN1", kind, "Synthetic Regime", date(2022, 3, 1), ("SYNTHETIC TRADING LIMITED",),
        registration_numbers=("01234567",), postcodes=("ZZ1 1ZZ",),
    )  # fmt: skip
    [hit] = Index([listed]).screen(Subject("s", ("Synthetic Trading Ltd",), "01234567", "ZZ11ZZ"))
    assert hit.result is expected  # every kind is still name-screened


def test_the_digest_binds_the_agreeing_values_and_ignores_their_formatting() -> None:
    listed = entry(
        "SYN1", "SYNTHETIC TRADING LIMITED", registration_numbers=("01234567", "07654321"),
        postcodes=("ZZ1 1ZZ", "ZZ2 2ZZ"),
    )  # fmt: skip

    def hit(number: str | None, postcode: str | None) -> Hit:
        [found] = Index([listed]).screen(Subject("s", ("Synthetic Trading Ltd",), number, postcode))
        return found

    first = hit("01234567", None)
    assert first.agreed == (Agreement(Corroboration.COMPANY_NUMBER, "01234567"),)
    assert hit("1234567", None).digest() == first.digest()  # the same company number
    assert hit("07654321", None).digest() != first.digest()
    assert hit(None, "zz11zz").digest() == hit(None, "ZZ1 1ZZ").digest()
    assert hit(None, "ZZ2 2ZZ").digest() != hit(None, "ZZ1 1ZZ").digest()


def test_every_alias_on_both_sides_is_scored_and_the_best_pair_kept() -> None:
    listed = entry("SYN1", "SYNTHETIC EMBARGO HOLDINGS", "SYN EMBARGO GROUP")
    [hit] = Index([listed]).screen(Subject("s", ("Unrelated Paving Ltd", "Syn Embargo Group Ltd")))
    assert (hit.subject_form, hit.matched_form) == ("Syn Embargo Group Ltd", "SYN EMBARGO GROUP")


def test_non_latin_names_are_scored_as_published() -> None:
    listed = entry("SYN1", "Synthetic Person", "Синтетический Человек")
    [hit] = Index([listed]).screen(Subject("s", ("Синтетический Человек",)))
    assert hit.matched_form == "Синтетический Человек"


@pytest.mark.parametrize(
    "supplier",
    ["Leeds City Council", "Northern Paving Ltd", "Acme Widgets Limited", "J Smith Plumbing"],
)
def test_known_negatives_raise_no_hit(supplier: str) -> None:
    listed = [entry("SYN1", "SYNTHETIC SANCTIONED TRADING LIMITED"),
              entry("SYN2", "SYNTHETIC EMBARGO HOLDINGS")]  # fmt: skip
    assert Index(listed).screen(Subject("s", (supplier,))) == []


def test_all_four_results_at_rule_level() -> None:
    strong = Index([entry("S", "SYN A LIMITED", registration_numbers=("01234567",))]).screen(
        Subject("s", ("Syn A Ltd",), "01234567")
    )
    possible = Index([entry("P", "SYN A LIMITED")]).screen(Subject("s", ("Syn A Ltd",)))
    assert overall(strong + possible, incomplete=True) is Result.STRONG
    assert overall(possible, incomplete=True) is Result.POSSIBLE
    assert overall([], incomplete=True) is Result.NOT_SCREENED
    assert overall([], incomplete=False) is Result.NO_MATCH


# Through the screener -----------------------------------------------------------------


class World:
    """A tenant's suppliers and company evidence, the list tables and the screening tables."""

    def __init__(self, related: RelatedRegistry | None = None) -> None:
        self.companies = MemoryStore()
        self.registry = Registry()
        self.lists = MemorySanctionStore()
        self.screening = MemoryScreeningStore(lists=self.lists)
        self.resolver = resolver(self.companies, self.registry)
        self.screener = Screener(
            self.lists, self.screening, self.companies, self.resolver, lambda: NOW, related
        )

    async def load(self, listed: ListFile) -> None:
        await ListLoader(self.lists, parse_file).load(listed.xml(), None)

    async def screen(self, tenant: UUID = TENANT_A, supplier: UUID | None = None) -> RunSummary:
        return await self.screener.screen(tenant, supplier)


def result_of(summary: RunSummary, supplier: UUID):  # type: ignore[no-untyped-def]
    return next(r for r in summary.results if r.supplier_id == supplier)


async def test_a_linked_company_with_an_agreeing_number_is_strong_and_opens_a_case() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    world.registry.company("01234567", "SYNTHETIC SANCTIONED TRADING LIMITED")
    await world.resolver.verify(TENANT_A, supplier, "01234567", yes)
    await world.load(sample())
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert found.result is Result.STRONG
    assert found.identity == (CheckState.COMPLETE, None)
    assert found.related == (CheckState.NOT_SCREENED, Reason.NO_KEY)  # no register here
    [hit] = found.hits
    # The held profile's postcode (LS1 1AA) disagrees with the listed one: no effect.
    assert hit.corroboration == (Corroboration.COMPANY_NUMBER,)
    assert summary.new_cases == 1 and len(world.screening.cases[TENANT_A]) == 1


async def test_direct_screening_runs_for_unlinked_and_non_company_suppliers() -> None:
    world = World()
    unlinked = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    person = world.companies.add(TENANT_A, "Synthetic Listed Person")
    await world.load(sample())
    summary = await world.screen()
    unlinked_result = result_of(summary, unlinked)
    assert unlinked_result.result is Result.POSSIBLE
    assert unlinked_result.identity == (CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED)
    person_result = result_of(summary, person)
    assert person_result.result is Result.POSSIBLE  # a person can't corroborate a supplier
    assert person_result.identity == (CheckState.NOT_APPLICABLE, None)
    assert person_result.related == (CheckState.NOT_APPLICABLE, None)
    pending = await world.screener.pending(TENANT_A)
    assert pending == [Pending(unlinked, Reason.COMPANY_UNVERIFIED)]  # never the person


async def test_a_non_company_supplier_with_a_retained_link_is_still_screened_directly() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Listed Person")
    await seed_link(world.companies, supplier, profile("01234567", "SYNTHETIC LISTED PERSON LTD"))
    await world.load(sample())
    found = result_of(await world.screen(), supplier)
    assert found.result is Result.POSSIBLE
    assert found.identity[0] is CheckState.NOT_APPLICABLE
    assert await world.screener.pending(TENANT_A) == []


async def test_a_retained_link_never_corroborates_a_non_company_supplier() -> None:
    world = World()
    # No legal form, so not a company; its old link's number is the one SYN0001 lists.
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading")
    await seed_link(world.companies, supplier, profile("01234567", "SYNTHETIC SANCTIONED TRADING"))
    await world.load(sample())
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert found.identity[0] is CheckState.NOT_APPLICABLE
    assert (found.result, [h.result for h in found.hits]) == (
        Result.POSSIBLE, [HitResult.POSSIBLE],
    )  # fmt: skip
    assert summary.new_cases == 1
    assert found.related == (CheckState.NOT_APPLICABLE, None)
    assert await world.screener.pending(TENANT_A) == []


async def test_no_hit_is_never_a_clearance_while_the_related_check_has_not_completed() -> None:
    world = World()  # no related register: the check can't run
    clean = world.companies.add(TENANT_A, "Northern Paving Ltd")
    world.registry.company("07654321", "NORTHERN PAVING LIMITED")
    await world.resolver.verify(TENANT_A, clean, "07654321", yes)
    await world.load(sample())
    found = result_of(await world.screen(), clean)
    assert (found.result, found.hits) == (Result.NOT_SCREENED, ())
    assert found.direct == (CheckState.COMPLETE, None) and found.identity[0] is CheckState.COMPLETE
    assert await world.screener.pending(TENANT_A) == [Pending(clean, Reason.NO_KEY)]


async def test_a_possible_hit_with_an_incomplete_check_keeps_case_block_and_pending() -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Embargo Holdings Ltd")
    await world.load(sample())
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert found.result is Result.POSSIBLE and summary.new_cases == 1
    assert await world.screener.pending(TENANT_A) == [Pending(supplier, Reason.COMPANY_UNVERIFIED)]


@pytest.mark.parametrize("invalid", [False, True], ids=["no list", "invalid list"])
async def test_a_failure_alone_opens_no_case_and_is_pending(invalid: bool) -> None:
    world = World()
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    reason = Reason.NO_ACTIVE_LIST
    if invalid:
        await ListLoader(world.lists, parse_file).load(b"<not a list", None)
        reason = Reason.LIST_INVALID
    summary = await world.screen()
    found = result_of(summary, supplier)
    assert (found.result, found.direct, found.hits) == (
        Result.NOT_SCREENED, (CheckState.NOT_SCREENED, reason), (),
    )  # fmt: skip
    assert summary.new_cases == 0 and not world.screening.cases.get(TENANT_A)
    assert Pending(supplier, reason) in await world.screener.pending(TENANT_A)


async def test_payments_on_or_after_designation_are_flagged_and_undated_stay_unknown() -> None:
    world = World()
    dated = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    undated = world.companies.add(TENANT_A, "Synthetic Embargo Holdings Ltd")
    world.screening.payments[(TENANT_A, dated)] = [
        (date(2022, 2, 28), Decimal("100.00")), (date(2022, 3, 1), Decimal("250.50")),
        (date(2026, 9, 8), Decimal("10.00")),
    ]  # fmt: skip
    await world.load(sample())
    summary = await world.screen()
    [dated_hit] = result_of(summary, dated).hits
    paid = await world.screener.paid_while_matched(TENANT_A, dated, dated_hit)
    assert paid is not None and (paid.payments, paid.total) == (2, Decimal("260.50"))
    [undated_hit] = result_of(summary, undated).hits
    assert await world.screener.paid_while_matched(TENANT_A, undated, undated_hit) is None


async def test_one_supplier_runs_alone_and_another_tenants_supplier_is_unknown() -> None:
    world = World()
    mine = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    theirs = world.companies.add(TENANT_B, "Synthetic Sanctioned Trading Ltd")
    await world.load(sample())
    summary = await world.screen(TENANT_A, mine)
    assert [r.supplier_id for r in summary.results] == [mine]
    with pytest.raises(SupplierNotFoundError):
        await world.screen(TENANT_A, theirs)
    assert TENANT_B not in world.screening.runs


async def test_an_unknown_supplier_is_refused() -> None:
    world = World()
    with pytest.raises(SupplierNotFoundError):
        await world.screen(TENANT_A, uuid4())


async def test_a_run_counts_every_result() -> None:
    world = World()
    world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    world.companies.add(TENANT_A, "Northern Paving Ltd")
    await world.load(
        ListFile("28/12/2026", [Designation("SYN1", ("SYNTHETIC SANCTIONED TRADING",))])
    )
    summary = await world.screen()
    assert summary.counts == {
        Result.STRONG: 0, Result.POSSIBLE: 1, Result.NOT_SCREENED: 1, Result.NO_MATCH: 0,
    }  # fmt: skip


async def test_a_supplier_not_screened_against_the_active_list_is_pending() -> None:
    world = World()
    person = world.companies.add(TENANT_A, "J Smith")
    assert await world.screener.pending(TENANT_A) == [Pending(person, Reason.NO_ACTIVE_LIST)]
    await world.load(sample("28/12/2026"))
    assert await world.screener.pending(TENANT_A) == [Pending(person, Reason.DIRECT_NOT_RUN)]
    await world.screen()
    assert await world.screener.pending(TENANT_A) == []
    # A newer list: the earlier complete check no longer counts.
    await world.load(sample("30/12/2026"))
    assert await world.screener.pending(TENANT_A) == [Pending(person, Reason.DIRECT_NOT_RUN)]
    await ListLoader(world.lists, parse_file).load(b"<not a list", None)
    assert await world.screener.pending(TENANT_A) == [Pending(person, Reason.LIST_INVALID)]


@pytest.mark.parametrize(
    "invalid", [False, True], ids=["missing to active", "invalid to recovered"]
)
async def test_pending_gives_the_current_reason_not_an_earlier_failure(invalid: bool) -> None:
    world = World()
    person = world.companies.add(TENANT_A, "J Smith")
    company = world.companies.add(TENANT_A, "Northern Paving Ltd")
    if invalid:
        await ListLoader(world.lists, parse_file).load(b"<not a list", None)
    await world.screen()  # fails: no list, or an invalid one
    await world.load(sample())
    # The identity reason is independent and stays; the direct check needs a re-run.
    assert await world.screener.pending(TENANT_A) == sorted(
        [Pending(person, Reason.DIRECT_NOT_RUN), Pending(company, Reason.DIRECT_NOT_RUN),
         Pending(company, Reason.COMPANY_UNVERIFIED)],
        key=lambda p: (str(p.supplier_id), p.reason.value),
    )  # fmt: skip
    assert len(world.screening.runs[TENANT_A]) == 1  # the failed run is kept
    await world.screen()
    assert await world.screener.pending(TENANT_A) == [Pending(company, Reason.COMPANY_UNVERIFIED)]


async def test_an_earlier_failure_gives_way_to_the_current_unavailable_reason() -> None:
    world = World()
    person = world.companies.add(TENANT_A, "J Smith")
    await world.screen()  # NO_ACTIVE_LIST
    await ListLoader(world.lists, parse_file).load(b"<not a list", None)
    assert await world.screener.pending(TENANT_A) == [Pending(person, Reason.LIST_INVALID)]


@pytest.mark.parametrize(
    ("supplier", "listed"),
    [
        ("Horizon Care Homes Ltd", "HORIZON"),  # a one-word listed name inside a longer one
        ("Synthetic", "SYNTHETIC ORE EXPORTS LIMITED"),  # a one-word supplier name
    ],
)
def test_a_single_word_never_matches_by_being_contained(supplier: str, listed: str) -> None:
    assert Index([entry("SYN1", listed)]).screen(Subject("s", (supplier,))) == []
    assert sanctions_score(supplier, listed) < 85


def test_single_words_still_match_whole_names_closely() -> None:
    [hit] = Index([entry("SYN1", "SYNTHETICORP")]).screen(Subject("s", ("Syntheticorp",)))
    assert hit.score == 100.0
    # Legal forms stay in the normalised name, so they count as a word.
    [formed] = Index([entry("SYN1", "SYNTHETICORP")]).screen(Subject("s", ("Syntheticorp Ltd",)))
    assert formed.score == sanctions_score("Syntheticorp Ltd", "SYNTHETICORP") >= 85
    [near] = Index([entry("SYN1", "SYNTHETICORP")]).screen(Subject("s", ("Synteticorp",)))
    assert near.score == sanctions_score("Synteticorp", "SYNTHETICORP") >= 85


def test_the_sanctions_rule_is_pinned_apart_from_the_company_rule() -> None:
    from spa.domain import screening

    assert (RULE, fingerprint()) == ("screen-name/2", EXPECTED_FINGERPRINT)
    assert screening.RULE_VERSION == "screen-name/1"  # Companies House matching is unchanged
    assert screening.fingerprint() == screening.EXPECTED_FINGERPRINT
