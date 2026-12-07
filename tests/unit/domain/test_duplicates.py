"""``dup/1``: reference forms, near matching, scope, reversals, caps, and the oracle."""

import dataclasses
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.duplicates import Reversal, Rule, Semantics, SlotState, SourcePolicy
from tests.unit.domain import duplicate_oracle as oracle

LEEDS = dup.POLICIES["leeds-spending"]
SHARED = SourcePolicy("synthetic-shared", Semantics.SHARED_KEY, 92, 0)
SEPT = date(2026, 9, 1)
T_MANIFEST = UUID("00000000-0000-4000-8000-00000000aaaa")
SUP_A = UUID("00000000-0000-4000-8000-0000000000a1")
SUP_B = UUID("00000000-0000-4000-8000-0000000000b1")


def manifest(period: date) -> UUID:
    return T_MANIFEST if period == SEPT else UUID(int=period.toordinal())


def slots(policy: SourcePolicy = LEEDS, missing: Sequence[date] = ()) -> list[dup.Slot]:
    out = []
    for m in dup.scope(policy, SEPT):
        if m in missing:
            out.append(dup.Slot(m, SlotState.ABSENT))
        else:
            out.append(dup.Slot(m, SlotState.CURRENT_RESOLVED, manifest(m), "name-norm/1", "f"))
    return out


_records = iter(range(1, 10**9))


def pay(
    day: date,
    amount: str,
    supplier: UUID = SUP_A,
    ref: str | None = None,
    period: date = SEPT,
    expense: str | None = "E",
) -> dup.Row:
    return dup.Row(
        uuid4(), manifest(period), period, next(_records), day, Decimal(amount), ref, expense,
        supplier,
    )  # fmt: skip


def run(
    rows: Sequence[dup.Row],
    keys: dict[UUID, str] | None = None,
    policy: SourcePolicy = LEEDS,
    missing: Sequence[date] = (),
    caps: dup.Caps | None = None,
) -> dup.Detection:
    target = dup.Target(policy, SEPT, T_MANIFEST)
    return dup.detect(target, slots(policy, missing), list(rows), keys or {}, caps or dup.Caps())


def pairs(detection: dup.Detection) -> set[tuple[UUID, UUID, Rule]]:
    return {(f.earlier.id, f.later.id, f.rule) for f in detection.flags}


# --- Reference forms (R56-I03) ---


def test_reference_formatting_drops_only_separators_symbols_controls_and_format_chars() -> None:
    assert dup.ref_format(" AB-12 / x ") == "ab12x"
    assert dup.ref_format("a\u200bb\x07c") == "abc"  # Cf and Cc removed
    assert dup.ref_format("a\ue000b") == "a\ue000b"  # private use kept
    assert dup.ref_format("--//  ") is None  # nothing left: unusable, not "equal"
    assert dup.ref_format(None) is None
    assert dup.ref_format("x\u00b2") == "x2"  # superscript two becomes a decimal digit


def test_swaps_never_move_a_decimal_digit_of_any_script() -> None:
    assert dup.swaps("ab1c") == ["ba1c"]
    assert dup.swaps("a\u0661b") == []  # Arabic-Indic one is Nd
    assert dup.swaps("aab") == ["aba"]  # equal neighbours give no swap


def test_transpositions_are_checked_up_to_64_normalized_characters_inclusive() -> None:
    def pair_at(length: int) -> dup.Detection:
        body = "x" * (length - 2)
        return run(
            [
                pay(SEPT, "900.00", ref=body + "ab"),
                pay(SEPT + timedelta(1), "900.00", ref=body + "ba"),
            ],
            policy=SHARED,
        )

    for length in (63, 64):
        d = pair_at(length)
        assert {f.rule for f in d.flags} == {Rule.SAME_SUPPLIER_NEAR_REFERENCE}
        assert d.aggregates.swap_not_checked == 0
    over = pair_at(65)
    assert {f.rule for f in over.flags} == {Rule.SAME_SUPPLIER_WINDOW}
    assert over.aggregates.swap_not_checked == 2  # both target references
    # Length is counted after normalization: U+FDFA alone becomes 15 kept characters.
    long = "\ufdfa" * 5  # 75 normalized characters from 5 raw ones
    d = run(
        [pay(SEPT, "900.00", ref=long + "ab"), pay(SEPT + timedelta(1), "900.00", ref=long + "ba")],
        policy=SHARED,
    )
    assert d.aggregates.swap_not_checked == 2


def test_an_equal_exact_reference_never_hides_an_earlier_format_variant() -> None:
    first = pay(SEPT, "900.00", ref="AB-12")
    second = pay(SEPT + timedelta(1), "900.00", ref="AB12")
    third = pay(SEPT + timedelta(2), "900.00", ref="AB12")
    got = pairs(run([first, second, third], policy=SHARED))
    assert (first.id, third.id, Rule.SAME_SUPPLIER_NEAR_REFERENCE) in got
    assert (second.id, third.id, Rule.SAME_SUPPLIER_REFERENCE) in got
    assert (first.id, second.id, Rule.SAME_SUPPLIER_NEAR_REFERENCE) in got


@pytest.mark.parametrize("swap_is_nearer", [True, False])
def test_rule_2_pairs_only_the_nearest_of_a_format_match_and_a_swap(swap_is_nearer: bool) -> None:
    # Found by the oracle property test: each kind of near match used to add its own pair.
    july = date(2026, 7, 1)
    same_form = pay(july, "900.00", ref="AB12", period=july)
    swapped = pay(july, "900.00", ref="BA12", period=july)
    if not swap_is_nearer:  # canonical order: date, period, record
        same_form, swapped = (dataclasses.replace(same_form, record=swapped.record),
                              dataclasses.replace(swapped, record=same_form.record))  # fmt: skip
    later = pay(SEPT, "900.00", ref="AB-12")
    nearer = swapped if swap_is_nearer else same_form
    got = pairs(run([same_form, swapped, later], policy=SHARED))
    assert {p for p in got if p[1] == later.id} == {
        (nearer.id, later.id, Rule.SAME_SUPPLIER_NEAR_REFERENCE)
    }


def test_two_forms_one_swap_from_a_shared_third_are_not_near() -> None:
    a = pay(SEPT, "900.00", ref="bacd")
    b = pay(SEPT + timedelta(1), "900.00", ref="abdc")
    assert {f.rule for f in run([a, b], policy=SHARED).flags} == {Rule.SAME_SUPPLIER_WINDOW}


def test_line_id_sources_run_no_reference_rule_and_say_so() -> None:
    a = pay(SEPT, "900.00", ref="R1")
    b = pay(SEPT + timedelta(1), "900.00", ref="R1")
    c = pay(SEPT + timedelta(2), "900.00", ref=None)
    flags = run([a, b, c]).flags
    assert {f.rule for f in flags} == {Rule.SAME_SUPPLIER_WINDOW}
    assert sorted(f.reference_relation for f in flags) == ["LINE_ID", "MISSING"]


# --- Near alias (rule 4) ---


def test_near_alias_definitions() -> None:
    assert dup.near_alias("n:abcdefgh", "n:abcdxfgh")
    assert not dup.near_alias("n:abcdefgh", "n:abcd1fgh")  # digit substituted
    assert dup.near_alias("n:a12x long name", "n:ab12x long name")  # inserted b, digits shift
    assert not dup.near_alias("n:unit 1 ltd x", "n:unit 12 ltd x")  # digit inserted
    assert not dup.near_alias("n:acme widgets ltd", "n:acme widgets lts")  # legal form
    assert not dup.near_alias("n:acme widgets ltd", "n:acme widgetsltd")  # final token merged
    assert not dup.near_alias("n:abcdefg", "n:abcdefh")  # under 8 characters
    assert not dup.near_alias("n:abcdefgh", "x:abcdxfgh")  # different branch
    assert dup.edited("abcd", "abdc") == ("c", "d")


def test_excluded_newer_neighbours_never_hide_a_valid_older_one() -> None:
    sup = {k: uuid4() for k in ("abcdefgh", "abcdxfgh", "abcd1fgh", "abcd2fgh")}
    keys = {v: "n:" + k for k, v in sup.items()}
    valid = pay(SEPT, "700.00", supplier=sup["abcdxfgh"])
    rows = [
        valid,
        pay(SEPT + timedelta(1), "700.00", supplier=sup["abcd1fgh"]),
        pay(SEPT + timedelta(2), "700.00", supplier=sup["abcd2fgh"]),
    ]
    target = pay(SEPT + timedelta(3), "700.00", supplier=sup["abcdefgh"])
    got = pairs(run([*rows, target], keys))
    assert (valid.id, target.id, Rule.NEAR_ALIAS_WINDOW) in got
    assert all(
        r is not Rule.NEAR_ALIAS_WINDOW or e == valid.id for e, t, r in got if t == target.id
    )


# --- Scope (R55-C03, R56-I03) ---


def test_leeds_reads_at_most_11_slots_and_may_2026_is_december_to_october() -> None:
    assert dup.v_max(LEEDS) == 11
    may = dup.scope(LEEDS, date(2026, 5, 1))
    assert (may[0], may[-1], len(may)) == (date(2025, 12, 1), date(2026, 10, 1), 11)
    sizes = {len(dup.scope(LEEDS, date(y, m, 1))) for y in range(2000, 2400) for m in range(1, 13)}
    assert sizes == {9, 10, 11}


def test_a_shared_key_policy_derives_its_own_scope() -> None:
    assert dup.v_max(SHARED) == 13  # 184 days back: never Leeds' 11


# --- Precedence, floor, ownership ---


def test_rule_3_below_500_is_counted_never_flagged_and_500_is_inclusive() -> None:
    a, b = pay(SEPT, "499.99"), pay(SEPT, "499.99")
    c, d = pay(SEPT, "500.00", supplier=SUP_B), pay(SEPT, "500.00", supplier=SUP_B)
    detection = run([a, b, c, d])
    assert pairs(detection) == {(c.id, d.id, Rule.SAME_SUPPLIER_WINDOW)}
    assert (detection.aggregates.below_floor_pairs, detection.aggregates.below_floor_amount) == (
        1,
        Decimal("499.99"),
    )


def test_only_pairs_whose_later_payment_is_in_the_target_are_owned() -> None:
    august = date(2026, 8, 1)
    before = pay(date(2026, 8, 30), "900.00", period=august)
    mine = pay(date(2026, 9, 2), "900.00")
    later_elsewhere = pay(date(2026, 9, 3), "900.00", period=date(2026, 10, 1))
    assert pairs(run([before, mine, later_elsewhere])) == {
        (before.id, mine.id, Rule.SAME_SUPPLIER_WINDOW)
    }


def test_severity_never_uses_same_day_or_expense_type() -> None:
    a, b = pay(SEPT, "6000.00", expense=None), pay(SEPT, "6000.00", expense=None)
    [flag] = run([a, b]).flags
    assert (flag.severity, flag.expense_relation, flag.day_gap) == (
        dup.Severity.MEDIUM,
        "MISSING",
        0,
    )


# --- Reversals (R55-C03, R56-I02) ---


def status(detection: dup.Detection, row: dup.Row) -> Reversal:
    for r in detection.reversals:
        if r.payment.id == row.id:
            return r.status
    for f in detection.flags:
        if f.later.id == row.id:
            return f.reversal
    return Reversal.NONE


def test_a_mutually_unique_covered_credit_suppresses_only_through_the_later_payment() -> None:
    a = pay(date(2026, 9, 2), "5000.00")
    b = pay(date(2026, 9, 8), "5000.00")
    credit = pay(date(2026, 10, 5), "-5000.00", period=date(2026, 10, 1))  # only b in reach
    detection = run([a, b, credit])
    [flag] = detection.flags
    assert (flag.reversal, flag.disposition, flag.credit_id) == (
        Reversal.MATCHED,
        "SUPPRESSED_REVERSAL",
        credit.id,
    )
    # The credit matched to the earlier copy instead: the pair stays a candidate.
    early = pay(date(2026, 9, 3), "5000.00", period=date(2026, 9, 1))
    detection = run([a, early, pay(date(2026, 9, 2), "-5000.00")])
    assert {f.disposition for f in detection.flags} == {"CANDIDATE"}


def test_a_credit_reachable_by_two_payments_is_contested_and_never_suppresses() -> None:
    a, b = pay(date(2026, 9, 2), "5000.00"), pay(date(2026, 9, 8), "5000.00")
    detection = run([a, b, pay(date(2026, 9, 10), "-5000.00")])
    assert status(detection, b) is Reversal.CONTESTED
    assert {f.disposition for f in detection.flags} == {"CANDIDATE"}


def test_two_credits_for_one_payment_are_contested() -> None:
    p = pay(date(2026, 9, 2), "5000.00")
    d = run([p, pay(date(2026, 9, 3), "-5000.00"), pay(date(2026, 9, 4), "-5000.00")])
    assert status(d, p) is Reversal.CONTESTED


def test_an_observed_unaligned_credit_makes_the_reversal_ambiguous() -> None:
    p = pay(date(2026, 9, 2), "5000.00")
    stray = pay(date(2026, 9, 10), "-5000.00", period=date(2027, 1, 1))  # >92 days early
    d = run([p, stray])
    assert status(d, p) is Reversal.AMBIGUOUS_CREDIT


def test_a_missing_shared_key_reference_is_a_possible_match_not_a_reversal() -> None:
    p = pay(date(2026, 9, 2), "5000.00", ref="INV-1")
    d = run([p, pay(date(2026, 9, 3), "-5000.00", ref=None)], policy=SHARED)
    assert status(d, p) is Reversal.AMBIGUOUS_CREDIT
    q = pay(date(2026, 9, 2), "5000.00", ref="INV-1")
    d = run([q, pay(date(2026, 9, 3), "-5000.00", ref="INV-1")], policy=SHARED)
    assert status(d, q) is Reversal.MATCHED


def test_an_internal_missing_month_leaves_the_reversal_incomplete() -> None:
    p = pay(date(2026, 9, 2), "5000.00")
    credit = pay(date(2026, 9, 3), "-5000.00")
    assert status(run([p, credit]), p) is Reversal.MATCHED
    d = run([p, credit], missing=[date(2026, 10, 1)])  # could hold a competing credit
    assert status(d, p) is Reversal.INCOMPLETE
    [row] = d.reversals
    assert (row.strong, row.possible, row.credit_id) == (1, 0, None)


def test_no_credit_with_full_coverage_is_none_and_without_it_incomplete() -> None:
    p = pay(date(2026, 9, 2), "5000.00")
    assert run([p]).aggregates.reversal_none == 1
    assert run([p], missing=[date(2026, 12, 1)]).aggregates.reversal_incomplete_unseen == 1


def test_unrelated_credits_neither_suppress_nor_change_a_pair() -> None:
    a, b = pay(date(2026, 9, 2), "5000.00"), pay(date(2026, 9, 8), "5000.00")
    unrelated = [
        pay(date(2026, 9, 9), "-5000.00", supplier=SUP_B),  # another supplier
        pay(date(2026, 9, 9), "-4999.99"),  # another amount
        pay(date(2026, 10, 10), "-5000.00", period=date(2026, 10, 1)),  # 32 days after b
    ]
    detection = run([a, b, *unrelated])
    assert pairs(detection) == pairs(run([a, b]))
    assert status(detection, b) is Reversal.NONE
    assert {f.disposition for f in detection.flags} == {"CANDIDATE"}


def test_dense_contested_credits_cost_window_counts_not_relations() -> None:
    positives = [pay(SEPT + timedelta(i % 20), "100.00") for i in range(1500)]
    credits = [pay(SEPT + timedelta(i % 20), "-100.00") for i in range(1500)]
    d = run([*positives, *credits])
    assert d.work["reversal_probes"] <= 4 * 1500
    with pytest.raises(dup.CapExceededError) as caught:
        run([*positives, *credits], caps=dup.Caps(reversal_rows=10))
    assert caught.value.cap == "reversal_rows"


# --- Caps ---


def test_caps_refuse_rather_than_truncate() -> None:
    rows = [pay(SEPT + timedelta(i % 14), "900.00", supplier=uuid4()) for i in range(10)]
    rows += [pay(SEPT, "900.00") for _ in range(5)]
    with pytest.raises(dup.CapExceededError) as caught:
        run(rows, caps=dup.Caps(flags=2))
    assert caught.value.cap == "flags" and not caught.value.candidate
    keys = {r.supplier: "n:abcdefg" + chr(0x61 + i) for i, r in enumerate(rows[:10])}
    with pytest.raises(dup.CapExceededError) as caught:
        run(rows, keys, caps=dup.Caps(bucket=3))
    assert caught.value.cap == "bucket" and caught.value.candidate


# --- Digests ---


def test_null_and_empty_encode_differently_and_the_digest_covers_every_attribute() -> None:
    assert dup.field_bytes(None) != dup.field_bytes("")
    a, b = pay(SEPT, "900.00"), pay(SEPT + timedelta(1), "900.00")
    d = run([a, b])
    ident = ("t", "leeds-spending", T_MANIFEST, "fp", "snap")
    one = dup.evidence_digest(ident, [1], [dup.flag_values(f) for f in d.flags], [])
    changed = [(*dup.flag_values(d.flags[0])[:-3], "HIGH", "CANDIDATE")]
    assert one != dup.evidence_digest(ident, [1], changed, [])


# --- The oracle ---

_KEYS = ["n:abcdefgh", "n:abcdxfgh", "n:abcd1fgh", "n:abcdefg", "n:abcdefgh ltd", "n:abcdefgh lts"]
_REFS = [None, "AB-12", "AB12", "ab12", "BA12", "AB21", "abcd", "bacd", "abdc", "--"]


@st.composite
def datasets(draw: st.DrawFn) -> tuple[list[dup.Row], dict[UUID, str], list[date]]:
    suppliers = [UUID(int=i + 1) for i in range(len(_KEYS))]
    keys = dict(zip(suppliers, _KEYS, strict=True))
    periods = [date(2026, m, 1) for m in (7, 8, 9, 10, 11)]
    n = draw(st.integers(1, 26))
    rows = []
    for i in range(n):
        period = draw(st.sampled_from(periods))
        offset = draw(st.integers(-100, 30))
        amount = draw(st.sampled_from(["120.00", "500.00", "900.00", "5000.00"]))
        sign = draw(st.sampled_from(["", "", "", "-"]))
        rows.append(
            dup.Row(
                UUID(int=1000 + i), manifest(period), period, i + 1,
                period + timedelta(days=offset), Decimal(sign + amount),
                draw(st.sampled_from(_REFS)), draw(st.sampled_from([None, "E", "F"])),
                draw(st.sampled_from(suppliers)),
            )
        )  # fmt: skip
    missing = draw(st.lists(st.sampled_from(dup.scope(LEEDS, SEPT)), max_size=2))
    return rows, keys, [m for m in missing if m != SEPT]


@pytest.mark.parametrize("policy", [LEEDS, SHARED], ids=["line_id", "shared_key"])
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(data=datasets())
def test_the_algorithm_equals_the_brute_force_oracle(
    policy: SourcePolicy, data: tuple[list[dup.Row], dict[UUID, str], list[date]]
) -> None:
    rows, keys, missing = data
    states = {s.period: s.state for s in slots(policy, missing)}
    live = [r for r in rows if states.get(r.period) is SlotState.CURRENT_RESOLVED]
    got = run(live, keys, policy, missing)
    want = oracle.expected(policy, T_MANIFEST, states, live, keys)
    assert {(f.earlier.id, f.later.id): int(f.rule) for f in got.flags} == want.pairs
    assert (got.aggregates.below_floor_pairs, got.aggregates.below_floor_amount) == (
        want.below_floor,
        want.below_amount,
    )
    seen = {
        r.payment.id: (r.status.value, r.strong, r.possible, r.credit_id) for r in got.reversals
    }
    for pid, (st_, s, w, c) in want.status.items():
        if pid in seen:
            assert seen[pid] == (st_, s, w, c)
        else:
            assert st_ in ("NONE", "INCOMPLETE") and s + w == 0
    for f in got.flags:
        assert f.reversal.value == want.status[f.later.id][0]


def test_the_public_scope_alias_leaves_the_rule_fingerprint_unchanged() -> None:
    assert dup.slots_for is dup._slots_for
    assert dup.fingerprint() == dup.EXPECTED_FINGERPRINT


@pytest.mark.parametrize("policy", [LEEDS, SHARED], ids=["line_id", "shared_key"])
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(data=datasets())
def test_an_unstored_reversal_is_derived_exactly_as_detection_decided_it(
    policy: SourcePolicy, data: tuple[list[dup.Row], dict[UUID, str], list[date]]
) -> None:
    # SPA-09 stores no row for NONE or relation-free INCOMPLETE; SPA-10 rebuilds the status
    # from the run's own slots and must agree with the independent oracle every time.
    rows, keys, missing = data
    snapshot = slots(policy, missing)
    states = {s.period: s.state for s in snapshot}
    live = [r for r in rows if states.get(r.period) is SlotState.CURRENT_RESOLVED]
    got = run(live, keys, policy, missing)
    want = oracle.expected(policy, T_MANIFEST, states, live, keys)
    stored = {r.payment.id for r in got.reversals}
    by_id = {r.id: r for r in live}
    for pid, (status, _, _, _) in want.status.items():
        if pid not in stored:
            assert cases.unstored_reversal(policy, by_id[pid], snapshot).value == status
