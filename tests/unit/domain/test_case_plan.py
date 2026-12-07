"""SPA-10 build plan: lineage, packing, digests, caps and the tenant aggregate (pure)."""

import dataclasses
import hashlib
import itertools
import random
from collections.abc import Callable, Iterable
from datetime import timedelta
from uuid import UUID

import pytest

from spa.domain import case_plan as cp
from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.case_plan import CaseCapError, DecidedRevision, OpenCase
from spa.domain.cases import Component, Exposure, PaymentIn, RevisionContent
from spa.domain.states import CaseState
from tests.unit.domain.case_builders import (
    POLICIES,
    SEPT,
    SUP2,
    TENANT,
    flag,
    manifest_of,
    pay,
    run_in,
)

RR, INC, SUP_ = CaseState.REVIEW_REQUIRED, CaseState.INCOMPLETE, CaseState.SUPERSEDED
CONF = CaseState.CONFIRMED_BY_HUMAN
GEN = 5


def ids() -> Callable[[], UUID]:
    counter = itertools.count(1)
    return lambda: UUID(int=0xFEED0000 + next(counter))


class World:
    """Payments A..H: one supplier and amount, three days apart, all in September."""

    def __init__(self) -> None:
        self.p = {n: pay(SEPT + timedelta(days=2 + 3 * i)) for i, n in enumerate("ABCDEFGH")}

    def ids(self, names: str) -> frozenset[UUID]:
        return frozenset(self.p[n].row.id for n in names)

    def comp(
        self, names: str, extra: Iterable[PaymentIn] = ()
    ) -> tuple[Component, RevisionContent]:
        ps = sorted([*(self.p[n] for n in names), *extra], key=lambda p: p.row.order)
        flags = [flag(ps[i], ps[i + 1]) for i in range(len(ps) - 1)]
        by_id = {p.row.id: p for p in ps}
        statuses = cases.member_statuses(by_id, {manifest_of(SEPT): run_in()}, POLICIES)
        [c] = cases.components(flags, by_id)
        return c, cases.revision_content(c, by_id, statuses, (), POLICIES, TENANT)

    def open(
        self,
        tag: int,
        names: str,
        status: CaseState = RR,
        digest: str = "0" * 64,
        superseded_by: UUID | None = None,
        linked: Iterable[UUID] = (),
        revision_no: int = 1,
    ) -> OpenCase:
        anchor = min((self.p[n] for n in names), key=lambda p: p.row.order)
        return OpenCase(
            case_id=UUID(int=tag), case_key=f"k{tag:04d}", family=cases.Family.SAME_SUPPLIER,
            status=status, version=3, revision_no=revision_no, superseded_by=superseded_by,
            head_members=self.ids(names), head_anchor_order=anchor.row.order, head_digest=digest,
            linked=frozenset(linked),
        )  # fmt: skip

    def decided(
        self, tag: int, names: str, digest: str = "d" * 64, gen: int = 2
    ) -> DecidedRevision:
        return DecidedRevision(
            case_id=UUID(int=tag), case_key=f"k{tag:04d}", family=cases.Family.SAME_SUPPLIER,
            revision_no=2, digest=digest, members=self.ids(names), decision_generation=gen,
        )  # fmt: skip


def plan(
    comps: list[tuple[Component, RevisionContent]],
    open_cases: list[OpenCase] = (),  # type: ignore[assignment]
    decided: list[DecidedRevision] = (),  # type: ignore[assignment]
    caps: cp.CaseCaps | None = None,
) -> cp.BuildPlan:
    return cp.plan(
        tenant_id=TENANT, generation=GEN, components=comps, open_cases=list(open_cases),
        decided=list(decided), caps=caps or cp.CaseCaps(), new_id=ids(),
    )  # fmt: skip


NEW1, NEW2 = UUID(int=0xFEED0001), UUID(int=0xFEED0002)


def test_an_earlier_copy_continues_the_open_case_with_a_new_revision() -> None:
    w = World()
    got = plan([w.comp("ABC")], [w.open(1, "BC")])
    [p] = got.projections
    assert (p.case_id, p.revision_no, p.links) == (UUID(int=1), 2, ())
    assert p.content is not None and p.content.anchor == w.p["A"].row.id
    assert (p.before, p.after) == (RR, RR) and got.supersessions == ()


def test_an_earlier_copy_of_a_decided_case_opens_a_linked_case() -> None:
    w = World()
    [p] = plan([w.comp("ABC")], decided=[w.decided(9, "BC")]).projections
    assert (p.case_id, p.revision_no, p.links, p.new_case_key is not None) == (
        NEW1, 1, (UUID(int=9),), True,
    )  # fmt: skip


def test_a_merge_of_open_and_decided_continues_the_open_case_and_links_the_decision() -> None:
    w = World()
    [p] = plan([w.comp("ABCD")], [w.open(1, "AB")], [w.decided(9, "CD")]).projections
    assert (p.case_id, p.links) == (UUID(int=1), (UUID(int=9),))


def test_a_merge_of_two_open_cases_absorbs_the_later_one() -> None:
    w = World()
    got = plan([w.comp("ABCD")], [w.open(2, "CD"), w.open(1, "AB")])
    assert [p.case_id for p in got.projections] == [UUID(int=1)]
    assert got.supersessions == (cp.Supersession(UUID(int=2), UUID(int=1), RR),)


def test_a_split_open_case_continues_with_the_first_piece_and_the_other_is_new() -> None:
    w = World()
    got = plan([w.comp("CD"), w.comp("AB")], [w.open(1, "ABCD")])
    first, second = got.projections
    assert (first.case_id, second.case_id, second.origin_case_id) == (
        UUID(int=1),
        NEW1,
        UUID(int=1),
    )


def test_a_split_decided_case_gives_two_linked_follow_ups() -> None:
    w = World()
    got = plan([w.comp("AB"), w.comp("CD")], decided=[w.decided(9, "ABCD")])
    assert [(p.case_id, p.links) for p in got.projections] == [
        (NEW1, (UUID(int=9),)), (NEW2, (UUID(int=9),)),
    ]  # fmt: skip


def test_an_unsupported_case_reopens_when_its_evidence_returns() -> None:
    w = World()
    [p] = plan([w.comp("AB")], [w.open(1, "AB", status=SUP_)]).projections
    assert (p.case_id, p.revision_no, p.before, p.after) == (UUID(int=1), 2, SUP_, RR)


def test_an_absorbed_case_never_reopens_and_its_disjoint_return_is_a_new_case() -> None:
    w = World()
    absorbed = w.open(1, "AB", status=SUP_, superseded_by=UUID(int=2))
    got = plan([w.comp("AB")], [absorbed, w.open(2, "CD")])
    [p] = got.projections
    assert (p.case_id, p.links, p.origin_case_id) == (NEW1, (), None)
    assert got.supersessions == (cp.Supersession(UUID(int=2), None, RR),)


def test_a_to_b_to_a_continues_the_follow_up_and_never_revives_the_old_decision() -> None:
    w = World()
    _, ab = w.comp("AB")
    d = w.decided(9, "AB", digest=ab.digest)
    f = w.open(1, "ABC", linked=[UUID(int=9)])
    [p] = plan([w.comp("AB")], [f], [d]).projections
    assert (p.case_id, p.revision_no, p.links) == (UUID(int=1), 2, ())


def test_unchanged_evidence_writes_no_revision_and_an_identical_decided_case_is_represented() -> (
    None
):
    w = World()
    c = w.comp("AB")
    [p] = plan([c], [w.open(1, "AB", digest=c[1].digest)]).projections
    assert (p.case_id, p.revision_no, p.content, p.before, p.after) == (
        UUID(int=1), 1, None, None, None,
    )  # fmt: skip
    [q] = plan([c], decided=[w.decided(9, "AB", digest=c[1].digest)]).projections
    assert (q.case_id, q.revision_no, q.content, q.links) == (UUID(int=9), 2, None, ())


def test_a_decided_member_left_out_of_a_follow_up_still_links_the_decision() -> None:
    # R89-01: D decided on {A, B, C}; F = {A, B} already links D; later {C, E} appears.
    w = World()
    d = w.decided(9, "ABC")
    ab = w.comp("AB")
    f = w.open(1, "AB", digest=ab[1].digest, linked=[UUID(int=9)])
    got = plan([ab, w.comp("CE")], [f], [d])
    assert [(p.case_id, p.links) for p in got.projections] == [
        (UUID(int=1), ()), (NEW1, (UUID(int=9),)),
    ]  # fmt: skip


def test_a_mixed_version_component_continues_through_an_unchanged_id_only() -> None:
    w = World()
    republished_b = pay(SEPT + timedelta(days=5))
    [p] = plan([w.comp("A", extra=[republished_b])], [w.open(1, "AB")]).projections
    assert (p.case_id, p.revision_no) == (UUID(int=1), 2)


def test_an_open_case_with_no_component_is_superseded_as_unsupported() -> None:
    w = World()
    got = plan([w.comp("CD")], [w.open(1, "AB", status=INC)])
    assert got.supersessions == (cp.Supersession(UUID(int=1), None, INC),)


def test_the_plan_is_deterministic_under_input_order() -> None:
    w = World()
    comps = [w.comp("AB"), w.comp("DE"), w.comp("GH")]
    opens = [w.open(1, "AB"), w.open(2, "EF"), w.open(3, "H")]
    one = plan(comps, opens)
    two = plan(list(reversed(comps)), list(reversed(opens)))
    assert one.plan_digest == two.plan_digest and one.batches == two.batches


def test_generated_histories_keep_links_acyclic_and_one_case_per_payment() -> None:
    rng = random.Random(7)  # noqa: S311 - seeded test data
    for _ in range(100):
        w = World()
        names = "ABCDEFGH"
        cuts = sorted(rng.sample(range(1, 8), rng.randint(0, 4)))
        groups = [names[a:b] for a, b in zip([0, *cuts], [*cuts, 8], strict=True)]
        comps = [w.comp(g) for g in groups if len(g) > 1]
        opens = [w.open(i + 1, g) for i, g in enumerate(rng.sample(groups, len(groups) // 2))]
        decided = [w.decided(50 + i, g) for i, g in enumerate(groups) if rng.random() < 0.3]
        decided = [d for d in decided if all(not (d.members & o.head_members) for o in opens)]
        got = plan(comps, opens, decided)
        decided_ids = {d.case_id for d in decided}
        for p in got.projections:
            assert set(p.links) <= decided_ids and p.case_id not in p.links
        owner: dict[UUID, UUID] = {}
        for p in got.projections:
            members = p.content.lines if p.content else ()
            for line in members:
                assert owner.setdefault(line.payment_id, p.case_id) == p.case_id


@pytest.mark.parametrize(
    ("reason", "caps", "setup"),
    [
        ("FLAGS", cp.CaseCaps(flags=1), "chain"),
        ("COMPONENT_TOO_LARGE", cp.CaseCaps(component_flags=1), "chain"),
        ("OPEN_CASES", cp.CaseCaps(open_cases=1), "opens"),
        ("LINEAGE_LIMIT", cp.CaseCaps(decided_per_payment=1), "decided"),
        ("LINEAGE_LIMIT", cp.CaseCaps(links_per_case=1), "decided"),
        ("BATCHES", cp.CaseCaps(batches=1, batch_cases=1), "two"),
    ],
)
def test_caps_refuse_before_any_plan_is_returned(
    reason: str, caps: cp.CaseCaps, setup: str
) -> None:
    w = World()
    comps, opens, decided = [w.comp("ABC")], [], []
    if setup == "opens":
        opens = [w.open(1, "ABC"), w.open(2, "GH")]
    if setup == "decided":
        decided = [w.decided(9, "AB"), w.decided(8, "BC", gen=3)]
    if setup == "two":
        comps = [w.comp("AB"), w.comp("DE")]
    with pytest.raises(CaseCapError) as err:
        plan(comps, opens, decided, caps)
    assert err.value.reason == reason


def test_packing_counts_actual_rows_and_a_maximal_component_fits_one_batch() -> None:
    pairs = []
    for i in range(2000):
        a = pay(SEPT + timedelta(days=i % 20), supplier=UUID(int=10_000 + i))
        b = pay(SEPT + timedelta(days=i % 20 + 1), supplier=UUID(int=10_000 + i))
        by_id = {a.row.id: a, b.row.id: b}
        statuses = cases.member_statuses(by_id, {}, POLICIES)
        [c] = cases.components([flag(a, b)], by_id)
        pairs.append((c, cases.revision_content(c, by_id, statuses, (), POLICIES, TENANT)))
    got = plan(pairs)
    assert len(got.projections) == 2000 and len(got.batches) > 1
    for batch in got.batches:
        assert batch.rows <= 10_000 and len(batch.items) <= 500
        written = [i.content for i in batch.items if isinstance(i, cp.Projection) and i.content]
        assert sum(len(x.flags) for x in written) <= 2_000
        assert batch.rows == 1 + sum(cp.row_cost(i) for i in batch.items)
    chain = [pay(SEPT + timedelta(days=i // 50), supplier=SUP2) for i in range(2001)]
    by_id = {p.row.id: p for p in chain}
    flags = [flag(chain[i], chain[i + 1]) for i in range(2000)]
    [c] = cases.components(flags, by_id)
    statuses = cases.member_statuses(by_id, {}, POLICIES)
    big = plan([(c, cases.revision_content(c, by_id, statuses, (), POLICIES, TENANT))])
    [batch] = big.batches
    assert batch.rows == 5 + 2000 + 2001 + 1


def test_the_items_digest_uses_the_shared_field_encoding() -> None:
    case, link, digest = UUID(int=1), UUID(int=9), "ab" * 32
    item = cp.Projection(
        case_id=case, revision_no=2, digest=digest, links=(link,), content=None,
        new_case_key=None, origin_case_id=None, before=None, after=None, pinned=None,
    )  # fmt: skip
    f = dup.field_bytes
    expected = hashlib.sha256(
        f("COMPONENT") + f(str(case)) + f("2") + f(digest) + f(str(link))
    ).hexdigest()
    assert cp.items_digest("COMPONENT", [item]) == expected
    sup = cp.Supersession(case, None, RR)
    assert (
        cp.items_digest("SUPERSEDE", [sup])
        == hashlib.sha256(f("SUPERSEDE") + f(str(case)) + f(None)).hexdigest()
    )


def test_the_aggregate_counts_a_bridge_across_families_once() -> None:
    # A, B, C same supplier (B credited); D a near-alias supplier's later copy of B.
    a, b, c = (pay(SEPT + timedelta(days=d)) for d in (2, 5, 8))
    d = pay(SEPT + timedelta(days=6), supplier=SUP2)
    credit = UUID(int=77)
    runs = {manifest_of(SEPT): run_in(reversals={b.row.id: (dup.Reversal.MATCHED, credit)})}
    by_id = {p.row.id: p for p in (a, b, c, d)}
    statuses = cases.member_statuses(by_id, runs, POLICIES)
    flags = [
        flag(a, b, status=dup.Reversal.MATCHED, credit=credit),
        flag(b, c),
        flag(b, d, rule=dup.Rule.NEAR_ALIAS_WINDOW),
    ]
    comps = cases.components(flags, by_id)
    pairs = [
        (
            x,
            cases.revision_content(x, by_id, statuses, (), POLICIES, TENANT)
            if x.has_candidate
            else None,
        )
        for x in comps
    ]
    per_family = sum((p[1].exposure for p in pairs if p[1]), Exposure.zero())
    agg = cp.aggregate(pairs, statuses)
    assert per_family == Exposure("1000.00")
    assert (agg.exposure, agg.components) == (Exposure("2000.00"), 1)


def test_the_aggregate_excludes_suppressed_only_groups_and_is_zero_without_cases() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=5))
    credit = UUID(int=78)
    runs = {manifest_of(SEPT): run_in(reversals={b.row.id: (dup.Reversal.MATCHED, credit)})}
    by_id = {a.row.id: a, b.row.id: b}
    statuses = cases.member_statuses(by_id, runs, POLICIES)
    [c] = cases.components([flag(a, b, status=dup.Reversal.MATCHED, credit=credit)], by_id)
    assert cp.aggregate([(c, None)], statuses) == cp.Aggregate(Exposure.zero(), 0, 0)
    assert cp.aggregate([], {}) == cp.Aggregate(Exposure.zero(), 0, 0)


def test_the_case_state_digest_covers_every_pinned_field() -> None:
    w = World()
    base, other = w.open(1, "AB"), w.open(2, "CD")
    one = cp.case_state_digest([base, other])
    assert one == cp.case_state_digest([other, base])
    changes: list[dict[str, object]] = [
        {"status": INC}, {"version": 4}, {"revision_no": 2}, {"superseded_by": UUID(int=2)},
    ]  # fmt: skip
    for change in changes:
        assert cp.case_state_digest([dataclasses.replace(base, **change), other]) != one  # type: ignore[arg-type]


def test_claim_order_prefers_an_active_case_then_the_earliest_head_anchor_not_the_key() -> None:
    w = World()
    later_anchor = w.open(1, "CD")  # smaller key, later anchor
    earlier_anchor = w.open(2, "AB")
    got = plan([w.comp("ABCD")], [later_anchor, earlier_anchor])
    assert [p.case_id for p in got.projections] == [UUID(int=2)]
    unsupported = w.open(3, "AB", status=SUP_)
    active = w.open(4, "CD")
    got = plan([w.comp("ABCD")], [unsupported, active])
    assert [p.case_id for p in got.projections] == [UUID(int=4)]
    assert got.supersessions == (cp.Supersession(UUID(int=3), UUID(int=4), SUP_),)
