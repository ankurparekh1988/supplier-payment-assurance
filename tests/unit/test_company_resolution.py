"""SPA-15 AC1: supplier identity against Companies House evidence, offline.

The store is in memory and keyed by tenant; Companies House is a scripted registry.
The database's own guards and isolation are proved in
``tests/integration/db/test_company_store.py``.
"""

from dataclasses import dataclass, field
from datetime import date
from uuid import UUID, uuid4

import pytest

from spa.app.screening import (
    CheckRecord,
    CheckState,
    CompanyResolver,
    ConcurrentLinkError,
    Kind,
    LatestChecks,
    Link,
    LookupFailedError,
    Method,
    NotApplicableError,
    Outcome,
    Pending,
    Profile,
    ProfileNotFoundError,
    Reason,
    Search,
    Supplier,
    SupplierNotFoundError,
)
from spa.domain.screening import Listed

TENANT_A = UUID("00000000-0000-4000-8000-0000000015a1")
TENANT_B = UUID("00000000-0000-4000-8000-0000000015b1")


@dataclass
class MemoryStore:
    """The worker's store, in memory: append-only checks and link versions per tenant."""

    suppliers_by_tenant: dict[UUID, dict[UUID, Supplier]] = field(default_factory=dict)
    checks: list[tuple[UUID, UUID, UUID, CheckRecord]] = field(default_factory=list)
    versions: dict[tuple[UUID, UUID], list[Link]] = field(default_factory=dict)

    def add(self, tenant: UUID, *aliases: str) -> UUID:
        supplier = Supplier(uuid4(), tuple(aliases))
        self.suppliers_by_tenant.setdefault(tenant, {})[supplier.id] = supplier
        return supplier.id

    async def supplier(self, tenant_id: UUID, supplier_id: UUID) -> Supplier | None:
        return self.suppliers_by_tenant.get(tenant_id, {}).get(supplier_id)

    async def suppliers(self, tenant_id: UUID) -> list[Supplier]:
        return sorted(self.suppliers_by_tenant.get(tenant_id, {}).values(), key=lambda s: s.id)

    async def record(self, tenant_id: UUID, supplier_id: UUID, check: CheckRecord) -> UUID:
        check_id = uuid4()
        self.checks.append((tenant_id, supplier_id, check_id, check))
        return check_id

    async def link(self, tenant_id: UUID, supplier_id: UUID) -> Link | None:
        history = self.versions.get((tenant_id, supplier_id), [])
        return history[-1] if history else None

    async def links(self, tenant_id: UUID) -> dict[UUID, Link]:
        return {s: v[-1] for (t, s), v in self.versions.items() if t == tenant_id and v}

    async def latest(self, tenant_id: UUID) -> dict[UUID, LatestChecks]:
        found: dict[UUID, LatestChecks] = {}
        for t, s, check_id, check in self.checks:
            if t != tenant_id:
                continue
            last = found.get(s, LatestChecks())
            searched = check.kind is Kind.SEARCH
            profiles = dict(last.profiles)
            if not searched and check.query is not None:
                profiles[check.query] = (check_id, check.outcome)
            found[s] = LatestChecks(
                check.outcome,
                check.outcome if searched else last.last_search,
                check.incomplete if searched else last.search_incomplete,
                profiles,
            )
        return found

    async def profile(self, tenant_id: UUID, check_id: UUID) -> Profile | None:
        for t, _, c, check in self.checks:
            if (t, c) == (tenant_id, check_id) and check.outcome is Outcome.FOUND:
                return check.profile
        return None

    async def write_link(self, tenant_id: UUID, supplier_id: UUID, link: Link) -> None:
        history = self.versions.setdefault((tenant_id, supplier_id), [])
        if link.version != len(history) + 1:
            raise ConcurrentLinkError
        history.append(link)

    def recorded(self, supplier_id: UUID) -> list[CheckRecord]:
        return [c for _, s, _, c in self.checks if s == supplier_id]


def profile(
    number: str,
    name: str,
    status: str = "active",
    incorporated: date | None = date(2010, 1, 4),
    dissolved: date | None = None,
    previous: tuple[str, ...] = (),
) -> Profile:
    return Profile(number, name, status, incorporated, dissolved, "LS1 1AA", previous, "d" * 64)


@dataclass
class Registry:
    """A scripted Companies House: canned searches and profiles, or a failure."""

    listed: dict[str, tuple[Listed, ...]] = field(default_factory=dict)
    profiles: dict[str, Profile] = field(default_factory=dict)
    incomplete: bool = False
    failure: Reason | None = None
    profile_failure: Reason | None = None
    calls: list[str] = field(default_factory=list)

    def company(self, number: str, name: str, status: str = "active", **kw: object) -> None:
        self.profiles[number] = profile(number, name, status, **kw)  # type: ignore[arg-type]

    async def search(self, query: str, supplier: UUID) -> Search:
        self.calls.append(f"search:{query}")
        if self.failure is not None:
            raise LookupFailedError(self.failure)
        items = self.listed.get(query)
        if items is None:
            items = tuple(Listed(p.number, p.name, p.status) for p in self.profiles.values())
        return Search(items, self.incomplete, "s" * 64)

    async def profile(self, number: str, supplier: UUID) -> Profile:
        self.calls.append(f"profile:{number}")
        if (self.failure or self.profile_failure) is not None:
            raise LookupFailedError(self.failure or self.profile_failure)  # type: ignore[arg-type]
        if number not in self.profiles:
            raise ProfileNotFoundError
        return self.profiles[number]


async def yes(_: Profile) -> bool:
    return True


async def no(_: Profile) -> bool:
    return False


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def registry() -> Registry:
    return Registry()


def resolver(store: MemoryStore, registry: Registry) -> CompanyResolver:
    return CompanyResolver(store, registry)


# --- Verification by an operator ---


async def test_a_confirmed_number_links_the_supplier(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    result = await resolver(store, registry).verify(TENANT_A, supplier, "01234567", yes)
    assert result.outcome is Outcome.FOUND
    assert result.linked is not None
    assert result.linked == Link(
        1, True, "01234567", Method.OPERATOR_CONFIRMED, result.linked.profile_check_id
    )
    assert result.identity.state is CheckState.COMPLETE
    [check] = store.recorded(supplier)
    assert (check.kind, check.outcome, check.profile) == (
        Kind.PROFILE,
        Outcome.FOUND,
        registry.profiles["01234567"],
    )
    assert await resolver(store, registry).pending(TENANT_A) == []


async def test_an_unconfirmed_verify_keeps_the_evidence_and_links_nothing(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    result = await resolver(store, registry).verify(TENANT_A, supplier, "01234567", no)
    assert (result.outcome, result.linked) == (Outcome.FOUND, None)
    assert (result.identity.state, result.identity.reason) == (
        CheckState.NOT_SCREENED,
        Reason.COMPANY_UNVERIFIED,
    )
    assert len(store.recorded(supplier)) == 1
    assert await store.link(TENANT_A, supplier) is None


async def test_verifying_an_unknown_number_records_not_found(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    result = await resolver(store, registry).verify(TENANT_A, supplier, "09999999", yes)
    assert (result.outcome, result.profile, result.linked) == (Outcome.NOT_FOUND, None, None)
    assert result.identity.reason is Reason.COMPANY_UNVERIFIED


async def test_reconfirming_the_linked_company_writes_no_new_version(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "ACME WIDGETS (NORTH) LIMITED")
    r = resolver(store, registry)
    await r.verify(TENANT_A, supplier, "01234567", yes)
    again = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert again.linked is None
    moved = await r.verify(TENANT_A, supplier, "07654321", yes)
    assert moved.linked is not None and (moved.linked.version, moved.linked.number) == (
        2,
        "07654321",
    )


async def test_an_unknown_supplier_is_refused(store: MemoryStore, registry: Registry) -> None:
    with pytest.raises(SupplierNotFoundError):
        await resolver(store, registry).search(TENANT_A, uuid4())
    assert registry.calls == []


# --- Search and the exact-current-name exception (O-3) ---


async def test_a_unique_exact_current_active_name_auto_links(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd", "ACME WIDGETS LIMITED")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "ACME HOLDINGS LIMITED")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is not None
    assert (result.linked.method, result.linked.number) == (
        Method.AUTO_EXACT_CURRENT,
        "01234567",
    )
    assert result.identity.state is CheckState.COMPLETE
    # The two spellings normalise alike: one search. The link rests on a profile read.
    assert registry.calls == ["search:ACME WIDGETS LIMITED", "profile:01234567"]
    kinds = [(c.kind, c.outcome) for c in store.recorded(supplier)]
    assert kinds == [(Kind.SEARCH, Outcome.FOUND), (Kind.PROFILE, Outcome.FOUND)]
    [candidate] = store.recorded(supplier)[0].candidates
    assert (candidate.number, candidate.exact, candidate.score) == ("01234567", True, 100.0)


async def test_a_previous_name_never_auto_links(store: MemoryStore, registry: Registry) -> None:
    supplier = store.add(TENANT_A, "Old Acme Ltd")
    registry.company("01234567", "NEW ACME LIMITED", previous=("OLD ACME LIMITED",))
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is None
    assert result.identity.reason is Reason.COMPANY_UNVERIFIED
    assert registry.calls == ["search:Old Acme Ltd"]


async def test_a_dissolved_exact_name_never_auto_links(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED", "dissolved", dissolved=date(2020, 1, 1))
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is None
    assert [c.number for c in result.candidates] == ["01234567"]
    assert result.identity.reason is Reason.COMPANY_UNVERIFIED


async def test_a_fuzzy_100_never_auto_links(store: MemoryStore, registry: Registry) -> None:
    supplier = store.add(TENANT_A, "Acme Ltd")
    registry.company("01234567", "ACME HOLDINGS LIMITED")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    [candidate] = result.candidates
    assert (candidate.score, candidate.exact) == (100.0, False)
    assert result.linked is None
    assert result.identity.reason is Reason.COMPANY_UNVERIFIED


async def test_word_order_is_a_candidate_not_a_link(store: MemoryStore, registry: Registry) -> None:
    supplier = store.add(TENANT_A, "Widgets Acme Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    [candidate] = result.candidates
    assert (candidate.score, candidate.exact, result.linked) == (100.0, False, None)


async def test_a_near_match_is_recorded_with_its_score_and_not_linked(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widget Supplies Ltd")
    registry.company("01234567", "ACME WIDGETS SUPPLIES LIMITED")
    registry.company("07654321", "NORTHERN PAVING LIMITED")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    [candidate] = result.candidates
    assert candidate.number == "01234567" and 85 <= candidate.score < 100
    assert (result.outcome, result.linked) == (Outcome.FOUND, None)


async def test_two_exact_active_companies_never_auto_link_and_are_ambiguous(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("SC123456", "ACME WIDGETS LTD")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert (result.outcome, result.linked) == (Outcome.AMBIGUOUS, None)
    assert result.identity.reason is Reason.COMPANY_AMBIGUOUS
    assert await resolver(store, registry).pending(TENANT_A) == [
        Pending(supplier, Reason.COMPANY_AMBIGUOUS)
    ]


async def test_an_exact_name_with_unknown_status_blocks_the_automatic_link(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "ACME WIDGETS LTD", "unknown")  # status missing
    r = resolver(store, registry)
    result = await r.search(TENANT_A, supplier)
    assert result.linked is None
    assert registry.calls == ["search:Acme Widgets Ltd"]  # no automatic profile read
    assert {c.number for c in result.candidates} == {"01234567", "07654321"}
    assert (await r.identity(TENANT_A, supplier)).reason is Reason.COMPANY_AMBIGUOUS
    await r.verify(TENANT_A, supplier, "01234567", yes)  # an operator still can
    assert (await r.identity(TENANT_A, supplier)).state is CheckState.COMPLETE


async def test_two_qualifying_profiles_without_a_confirmed_choice_stay_ambiguous(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widget Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "ACME WIDGET SERVICES LIMITED")
    r = resolver(store, registry)
    result = await r.search(TENANT_A, supplier)
    assert (result.outcome, result.linked) == (Outcome.AMBIGUOUS, None)
    assert len(result.candidates) == 2
    assert await store.link(TENANT_A, supplier) is None
    assert (await r.identity(TENANT_A, supplier)).reason is Reason.COMPANY_AMBIGUOUS
    # The operator confirms one: the ambiguity is resolved by that choice alone.
    await r.verify(TENANT_A, supplier, "01234567", yes)
    assert (await r.identity(TENANT_A, supplier)).state is CheckState.COMPLETE


async def test_a_search_stopped_at_its_page_limit_still_auto_links_one_exact_active_name(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.incomplete = True
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.incomplete and result.linked is not None
    assert (result.linked.method, result.linked.number) == (
        Method.AUTO_EXACT_CURRENT,
        "01234567",
    )
    assert result.identity.state is CheckState.COMPLETE
    assert store.recorded(supplier)[0].incomplete  # the evidence keeps the stop


async def test_a_profile_that_no_longer_matches_is_not_auto_linked(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.listed["Acme Widgets Ltd"] = (Listed("01234567", "ACME WIDGETS LIMITED", "active"),)
    registry.company("01234567", "ACME WIDGETS LIMITED", "liquidation")
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is None
    assert [c.kind for c in store.recorded(supplier)] == [Kind.SEARCH, Kind.PROFILE]


# --- Reversal ---


async def test_unlink_reverses_both_kinds_with_a_new_version(
    store: MemoryStore, registry: Registry
) -> None:
    auto = store.add(TENANT_A, "Acme Widgets Ltd")
    confirmed = store.add(TENANT_A, "Beta Paving Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "BETA PAVING LIMITED")
    r = resolver(store, registry)
    assert (await r.search(TENANT_A, auto)).linked is not None
    assert (await r.verify(TENANT_A, confirmed, "07654321", yes)).linked is not None
    for supplier in (auto, confirmed):
        unlink = await r.unlink(TENANT_A, supplier)
        assert unlink == Link(2, False)
        state = await r.identity(TENANT_A, supplier)
        assert (state.state, state.reason) == (CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED)
        assert await r.unlink(TENANT_A, supplier) is None  # nothing left to reverse
    # Evidence is kept: every version and check stays.
    assert [v.linked for v in store.versions[(TENANT_A, auto)]] == [True, False]


async def test_a_search_after_an_unlink_does_not_relink(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    await r.search(TENANT_A, supplier)
    await r.unlink(TENANT_A, supplier)
    again = await r.search(TENANT_A, supplier)
    assert again.linked is None
    assert again.identity.reason is Reason.COMPANY_UNVERIFIED


async def test_a_stale_link_version_is_refused(store: MemoryStore, registry: Registry) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    await store.write_link(TENANT_A, supplier, Link(1, True, "01234567", Method.OPERATOR_CONFIRMED))
    with pytest.raises(ConcurrentLinkError):
        await store.write_link(TENANT_A, supplier, Link(1, False))


# --- Tenants ---


async def test_identical_names_in_two_tenants_resolve_separately(
    store: MemoryStore, registry: Registry
) -> None:
    a = store.add(TENANT_A, "Acme Widgets Ltd")
    b = store.add(TENANT_B, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    await r.search(TENANT_A, a)
    assert (await r.identity(TENANT_A, a)).state is CheckState.COMPLETE
    assert (await r.identity(TENANT_B, b)).reason is Reason.COMPANY_UNVERIFIED
    assert await r.pending(TENANT_B) == [Pending(b, Reason.COMPANY_UNVERIFIED)]
    with pytest.raises(SupplierNotFoundError):
        await r.identity(TENANT_B, a)


# --- Failures: not screened, with a re-run entry, never retried ---


@pytest.mark.parametrize("reason", [Reason.NO_KEY, Reason.CH_RATE_LIMITED, Reason.CH_UNAVAILABLE])
async def test_a_failed_call_is_not_screened_with_a_pending_entry(
    store: MemoryStore, registry: Registry, reason: Reason
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.failure = reason
    r = resolver(store, registry)
    result = await r.search(TENANT_A, supplier)
    assert result.outcome.value == reason.value
    assert (result.identity.state, result.identity.reason) == (CheckState.NOT_SCREENED, reason)
    assert registry.calls == ["search:Acme Widgets Ltd"]  # once: no retry
    assert await r.pending(TENANT_A) == [Pending(supplier, reason)]
    verify = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert (verify.outcome.value, verify.linked) == (reason.value, None)
    # A later successful call clears the failure reason; only a link completes identity.
    registry.failure = None
    assert (await r.search(TENANT_A, supplier)).identity.state is CheckState.COMPLETE


async def test_a_failed_profile_after_an_exact_search_leaves_no_link(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.listed["Acme Widgets Ltd"] = (Listed("01234567", "ACME WIDGETS LIMITED", "active"),)
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is None  # profile 404: nothing to rest a link on
    assert [c.outcome for c in store.recorded(supplier)] == [Outcome.FOUND, Outcome.NOT_FOUND]


# --- Non-company suppliers (O-1) ---


async def seed_link(store: MemoryStore, supplier: UUID, company: Profile) -> Link:
    """Write a found profile check and a confirmed link directly, as older evidence."""
    check = CheckRecord(Kind.PROFILE, Outcome.FOUND, company.number, company, digest="d" * 64)
    check_id = await store.record(TENANT_A, supplier, check)
    current = await store.link(TENANT_A, supplier)
    link = Link(
        (current.version if current else 0) + 1, True, company.number,
        Method.OPERATOR_CONFIRMED, check_id,
    )  # fmt: skip
    await store.write_link(TENANT_A, supplier, link)
    return link


@pytest.mark.parametrize("linked", [False, True])
async def test_a_non_company_supplier_is_never_looked_up_linked_or_not(
    store: MemoryStore, registry: Registry, linked: bool
) -> None:
    supplier = store.add(TENANT_A, "North Community Trust")
    registry.company("01234567", "NORTH COMMUNITY TRUST")
    r = resolver(store, registry)
    held = (
        await seed_link(store, supplier, profile("01234567", "NORTH COMMUNITY TRUST"))
        if linked
        else None
    )
    before = (list(store.checks), list(store.versions.get((TENANT_A, supplier), [])))
    with pytest.raises(NotApplicableError):
        await r.search(TENANT_A, supplier)
    with pytest.raises(NotApplicableError):
        await r.verify(TENANT_A, supplier, "01234567", yes)
    # Nothing was requested, recorded or linked.
    assert registry.calls == []
    assert (store.checks, store.versions.get((TENANT_A, supplier), [])) == before
    state = await r.identity(TENANT_A, supplier)
    assert state.state is CheckState.NOT_APPLICABLE and state.reason is None
    assert state.link == held  # kept as evidence, never making it apply
    assert await r.pending(TENANT_A) == []
    counts = await r.counts(TENANT_A)
    assert (counts.suppliers, counts.not_applicable, counts.not_screened) == (1, 1, {})
    if held is not None and held.profile_check_id is not None:
        # Its dated evidence stays readable, and unlink still reverses it.
        assert await store.profile(TENANT_A, held.profile_check_id) is not None
        assert await r.unlink(TENANT_A, supplier) == Link(2, False)
        assert registry.calls == []


async def test_counts_split_links_by_method_and_failures_by_reason(
    store: MemoryStore, registry: Registry
) -> None:
    auto = store.add(TENANT_A, "Acme Widgets Ltd")
    confirmed = store.add(TENANT_A, "Beta Paving Ltd")
    store.add(TENANT_A, "Gamma Signs Ltd")
    store.add(TENANT_A, "J Smith")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "BETA PAVING LIMITED")
    r = resolver(store, registry)
    await r.search(TENANT_A, auto)
    await r.verify(TENANT_A, confirmed, "07654321", yes)
    counts = await r.counts(TENANT_A)
    assert counts.suppliers == 4 and counts.not_applicable == 1
    assert counts.linked == {"AUTO_EXACT_CURRENT": 1, "OPERATOR_CONFIRMED": 1}
    assert counts.not_screened == {"COMPANY_UNVERIFIED": 1}


# --- Evidence an automatic link needs (R264-03) ---


async def test_an_incomplete_search_links_an_exact_name_only_after_its_profile_read(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.incomplete = True
    r = resolver(store, registry)
    result = await r.search(TENANT_A, supplier)
    assert registry.calls == ["search:Acme Widgets Ltd", "profile:01234567"]
    assert result.linked is not None and await r.pending(TENANT_A) == []


async def test_an_incomplete_search_without_an_exact_name_stays_pending_as_incomplete(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGET LIMITED")  # near, not exact
    registry.incomplete = True
    r = resolver(store, registry)
    result = await r.search(TENANT_A, supplier)
    assert (result.linked, result.identity.reason) == (None, Reason.CH_INCOMPLETE)
    assert registry.calls == ["search:Acme Widgets Ltd"]  # no profile read
    assert await r.pending(TENANT_A) == [Pending(supplier, Reason.CH_INCOMPLETE)]
    # The evidence still supports an operator's verification.
    assert (await r.verify(TENANT_A, supplier, "01234567", yes)).linked is not None


@pytest.mark.parametrize(
    ("second", "status"),
    [("SC123456", "active"), ("07654321", "unknown")],
    ids=["two-exact-active", "exact-with-unknown-status"],
)
async def test_an_incomplete_search_still_needs_a_person_for_a_second_exact_name(
    store: MemoryStore, registry: Registry, second: str, status: str
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company(second, "ACME WIDGETS LTD", status)
    registry.incomplete = True
    result = await resolver(store, registry).search(TENANT_A, supplier)
    assert result.linked is None
    assert registry.calls == ["search:Acme Widgets Ltd"]
    assert result.identity.reason is Reason.COMPANY_AMBIGUOUS


async def test_a_profile_for_another_number_never_links_on_either_path(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.listed["Acme Widgets Ltd"] = (Listed("01234567", "ACME WIDGETS LIMITED", "active"),)
    registry.profiles["01234567"] = profile("07654321", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    assert (await r.search(TENANT_A, supplier)).linked is None
    shown: list[Profile] = []

    async def confirm(p: Profile) -> bool:
        shown.append(p)
        return True

    result = await r.verify(TENANT_A, supplier, "1234567", confirm)  # canonical 01234567
    assert (result.outcome, result.profile, result.linked, shown) == (
        Outcome.CH_UNAVAILABLE, None, None, [],
    )  # fmt: skip
    assert registry.calls == ["search:Acme Widgets Ltd", "profile:01234567", "profile:01234567"]
    assert [c.outcome for c in store.recorded(supplier)][1:] == [Outcome.CH_UNAVAILABLE] * 2
    assert await store.link(TENANT_A, supplier) is None


# --- Re-checking a linked company (R264-04) ---


async def test_a_failed_recheck_of_the_linked_company_is_pending_until_it_recovers(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    await r.verify(TENANT_A, supplier, "01234567", yes)
    registry.failure = Reason.CH_RATE_LIMITED
    failed = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert (failed.identity.state, failed.identity.reason) == (
        CheckState.NOT_SCREENED, Reason.CH_RATE_LIMITED,
    )  # fmt: skip
    assert failed.identity.link is not None  # the link stays; it isn't currently checked
    assert await r.pending(TENANT_A) == [Pending(supplier, Reason.CH_RATE_LIMITED)]
    registry.failure = None
    recovered = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert (recovered.linked, recovered.identity.state) == (None, CheckState.COMPLETE)
    assert len(store.versions[(TENANT_A, supplier)]) == 1  # same facts: idempotent
    assert await r.pending(TENANT_A) == []


async def test_a_company_that_is_no_longer_found_is_pending(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    await r.verify(TENANT_A, supplier, "01234567", yes)
    del registry.profiles["01234567"]
    gone = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert (gone.outcome, gone.identity.reason) == (Outcome.NOT_FOUND, Reason.COMPANY_UNVERIFIED)


async def test_confirmed_changed_facts_become_the_linked_evidence(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(store, registry)
    first = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert first.linked is not None
    registry.company("01234567", "ACME WIDGETS LIMITED", "dissolved", dissolved=date(2026, 9, 6))
    refused = await r.verify(TENANT_A, supplier, "01234567", no)
    assert refused.linked is None and len(store.versions[(TENANT_A, supplier)]) == 1
    changed = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert changed.linked is not None
    assert (changed.linked.version, changed.linked.method) == (2, Method.OPERATOR_CONFIRMED)
    assert changed.linked.profile_check_id != first.linked.profile_check_id
    held = await store.profile(TENANT_A, changed.linked.profile_check_id)  # type: ignore[arg-type]
    assert held is not None and (held.status, held.dissolved_on) == ("dissolved", date(2026, 9, 6))
    # Earlier versions and checks are kept.
    assert store.versions[(TENANT_A, supplier)][0].profile_check_id == (
        first.linked.profile_check_id
    )
    again = await r.verify(TENANT_A, supplier, "01234567", yes)
    assert again.linked is None and len(store.versions[(TENANT_A, supplier)]) == 2


async def test_an_unrelated_candidate_never_displaces_a_valid_link(
    store: MemoryStore, registry: Registry
) -> None:
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "ACME WIDGETS (NORTH) LIMITED")
    r = resolver(store, registry)
    linked = (await r.verify(TENANT_A, supplier, "01234567", yes)).linked
    await r.verify(TENANT_A, supplier, "07654321", no)  # shown, refused
    registry.failure = Reason.CH_UNAVAILABLE
    await r.verify(TENANT_A, supplier, "07654321", yes)  # another number fails
    await r.search(TENANT_A, supplier)  # a search fails
    state = await r.identity(TENANT_A, supplier)
    assert (state.state, state.link) == (CheckState.COMPLETE, linked)
    assert await r.pending(TENANT_A) == []


# --- Throttling stops the run (R264-05) ---


async def test_a_429_marks_the_result_throttled_on_search_and_on_the_automatic_profile(
    store: MemoryStore, registry: Registry
) -> None:
    searched = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.profile_failure = Reason.CH_RATE_LIMITED
    r = resolver(store, registry)
    result = await r.search(TENANT_A, searched)
    assert result.throttled and result.linked is None
    assert result.identity.reason is Reason.CH_RATE_LIMITED
    registry.profile_failure, registry.failure = None, Reason.CH_RATE_LIMITED
    other = store.add(TENANT_A, "Beta Paving Ltd")
    assert (await r.search(TENANT_A, other)).throttled
    registry.failure = Reason.CH_UNAVAILABLE
    assert not (await r.search(TENANT_A, other)).throttled
