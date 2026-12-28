"""The offer: only true claims and what they support, offered; the server completes the rest.

Every draft the narrowed schema allows must complete into one the unchanged validator
accepts, except a substantive assessment the model gave no claim or reason for: the server
never chooses evidence on the model's behalf.
"""

import itertools
import json
from datetime import date
from typing import Any

from spa.agent.citations import Valid, pairs_of
from spa.agent.draft import BOUNDS, STANCE, Claim
from spa.agent.offer import SIDE, Offer, complete, offer, offered_schema
from spa.agent.pack import ModelInputManifest
from spa.domain.evidence import Evidence
from tests.unit.agent.example import P_A, P_B, P_C, RUN, flag, member
from tests.unit.agent.test_citations import (
    DAY_A,
    DAY_B,
    DAY_C,
    GOOD,
    STATUS,
    _allowed,
    check,
    claim,
    draft,
    example,
)

APRIL = date(2026, 4, 1)


def _offer(shown: ModelInputManifest, registered: dict[str, Evidence]) -> Offer:
    return offer(shown, manifests={1: shown}, registered=registered, run_id=RUN, request_no=1,
                 status=STATUS)  # fmt: skip


def _keys(o: Offer) -> set[tuple[str, str, str | None]]:
    return {(c.predicate, c.subject, c.object) for c in o.claims}


async def _completed(body: dict[str, Any], shown: ModelInputManifest, reg: dict[str, Evidence]):  # type: ignore[no-untyped-def]
    o = _offer(shown, reg)
    raw = complete(json.dumps(body), o, shown)
    return json.loads(raw), await check(raw, shown, reg)


async def test_only_true_claims_are_offered_for_the_case_run_8_failed_on() -> None:
    # The same source and supplier and amount, but March and April: run 8's shape.
    later = member(P_B, "COPY", DAY_B, 342, period=APRIL)
    shown, registered = await example(b=later)
    keys = _keys(_offer(shown, registered))
    assert ("different_source_period", "p1", "p2") in keys
    assert ("same_source_period", "p1", "p2") not in keys
    assert {("same_gross", "p1", "p2"), ("same_supplier_text", "p1", "p2"),
            ("flagged_pair", "f1", None), ("no_credit", "p1", None)} <= keys  # fmt: skip
    assert not {("different_gross", "p1", "p2"), ("credit_matched", "p2", None)} & keys


async def test_reasons_and_assessments_follow_the_offered_claims() -> None:
    shown, registered = await example()
    o = _offer(shown, registered)
    assert {r.code for r in o.reasons} >= {"same_amount_and_supplier", "flagged_by_rule"}
    assert "amount_differs" not in {r.code for r in o.reasons}
    # Nothing in the worked example challenges the pair, so only two assessments remain.
    assert o.assessments == ("possible_duplicate", "undetermined")
    # Both dates and credit states are shown, so neither field can be listed as missing.
    missing = dict(o.missing)
    assert "payment_date" not in missing and "credit_status" not in missing
    assert missing["invoice_reference"] == ("p1", "p2")


async def test_completion_adds_the_opposing_claim_a_one_sided_draft_left_out() -> None:
    later = member(P_B, "COPY", DAY_B, 342, period=APRIL)
    shown, registered = await example(b=later)
    one_sided = draft(claims=[claim("k1", "same_gross", "p1", "p2")],
                      reasoning=[], missing=[], next_steps=[])  # fmt: skip
    failed = await check(one_sided, shown, registered)
    assert not isinstance(failed, Valid)
    body, result = await _completed(one_sided, shown, registered)
    assert isinstance(result, Valid), result
    assert {"predicate": "different_source_period", "subject": "p1", "object": "p2"}.items() <= {
        k: v for c in body["claims"] if c["predicate"] == "different_source_period"
        for k, v in c.items()
    }.items()  # fmt: skip


async def test_completion_cites_a_reasons_own_claims_and_drops_a_contradicted_limitation() -> None:
    shown, registered = await example()
    body = draft(claims=[claim("k1", "same_gross", "p1", "p2")],
                 reasoning=[{"code": "same_amount_and_supplier", "claims": ["k1"]}],
                 limitations=["supplier_text_not_compared"])  # fmt: skip
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    cited = {c["id"]: c["predicate"] for c in done["claims"]}
    [reason] = [r for r in done["reasoning"] if r["code"] == "same_amount_and_supplier"]
    assert sorted(cited[k] for k in reason["claims"]) == ["same_gross", "same_supplier_text"]
    assert "supplier_text_not_compared" not in done["limitations"]


STATED = ["no_invoice_data", "no_remittance_data"]
"""The limitations the published records always have, so the server always states them."""


async def test_a_valid_draft_completes_with_only_the_always_true_limitations_added() -> None:
    shown, registered = await example()
    done, result = await _completed(GOOD, shown, registered)
    assert isinstance(result, Valid) and done == {**GOOD, "limitations": STATED}


async def test_a_valid_draft_with_its_own_ids_keeps_its_claims_and_reasons() -> None:
    # Fixtures and the browser tests' scripted model don't use the offer's ids.
    shown, registered = await example()
    renamed = {c["id"]: f"k{20 - i}" for i, c in enumerate(GOOD["claims"])}
    body = json.loads(json.dumps(GOOD))
    for c in body["claims"]:
        c["id"] = renamed[c["id"]]
    for r in body["reasoning"]:
        r["claims"] = [renamed[k] for k in r["claims"]]
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid) and done == {**body, "limitations": STATED}


async def test_every_draft_the_offered_schema_allows_completes_valid_unless_unsupported() -> None:
    later = [
        member(P_B, "COPY", DAY_B, 342, period=APRIL),
        member(P_B, "COPY", DAY_B, 342, gross=999900),
        member(P_B, "COPY", DAY_A, 342, reversal_status="MATCHED"),
    ]
    cases = [await example(), *[await example(b=b) for b in later]]
    # Two flags on one case: each pair has its own reasons and its own opposing signals.
    third = member(P_C, "COPY", DAY_C, 501, period=APRIL)
    cases.append(await example(extra=[third], flags=[flag(), flag(P_A, P_C)]))
    for shown, registered in cases:
        o = _offer(shown, registered)
        by_id = {c.id: c for c in o.claims}
        schema = offered_schema(o)
        picks: list[tuple[Claim, ...]] = [(), *((c,) for c in o.claims)]
        picks += list(itertools.combinations(o.claims, 2))
        for assessment, reason, chosen in itertools.product(
            o.assessments, [None, *o.reasons], picks
        ):
            body = {
                "assessment": assessment,
                "claims": [
                    {"id": c.id, "predicate": c.predicate, "subject": c.subject, "object": c.object}
                    for c in chosen
                ],
                "missing": [],
                "next_steps": [],
                "reasoning": []
                if reason is None
                else [{"code": reason.code, "claims": list(reason.claims)}],
                "limitations": ["no_invoice_data"] if assessment == "undetermined" else [],
            }
            assert _allowed(schema, body), body
            raw = complete(json.dumps(body), o, shown)
            result = await check(raw, shown, registered)
            selected = [*chosen, *(by_id[k] for k in (reason.claims if reason else ()))]
            side = SIDE.get(assessment)
            backed = side is None or any(
                STANCE[c.predicate] == side and pairs_of(c, shown) for c in selected
            )
            if backed:
                assert isinstance(result, Valid), (assessment, reason, chosen, result)
            else:
                assert not isinstance(result, Valid) and result.codes == ("completeness",)


async def test_the_offered_schema_stays_within_azures_limits() -> None:
    def walk(schema: dict[str, Any], depth: int) -> tuple[int, int]:
        inner = [(s, depth) for s in schema.get("anyOf", [])]
        if schema.get("type") == "array":
            inner.append((schema["items"], depth))
        props = schema.get("properties", {})
        inner += [(s, depth + 1) for s in props.values()]
        found = [walk(s, d) for s, d in inner]
        return len(props) + sum(n for n, _ in found), max([depth, *(d for _, d in found)])

    # Every claim holds most often on the worked example and a two-month copy of it.
    for b in (None, member(P_B, "COPY", DAY_B, 342, period=APRIL)):
        shown, registered = await example(b=b)
        properties, depth = walk(offered_schema(_offer(shown, registered)), 0)
        assert properties <= 100 and depth <= 5, (properties, depth)


async def test_every_reason_a_matched_credit_offers_fits_in_one_draft() -> None:
    # A live matched-credit draft was refused as off-schema: it had five offered reasons.
    shown, registered = await example(b=member(P_B, "COPY", DAY_A, 342, reversal_status="MATCHED"))
    o = _offer(shown, registered)
    assert len(o.reasons) == 5
    body = {
        "assessment": "likely_legitimate",
        "claims": [
            {"id": c.id, "predicate": c.predicate, "subject": c.subject, "object": c.object}
            for c in o.claims
        ],
        "missing": [],
        "next_steps": [],
        "reasoning": [{"code": r.code, "claims": list(r.claims)} for r in o.reasons],
        "limitations": [],
    }
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    assert len(done["reasoning"]) == 5


async def test_completion_keeps_the_first_missing_items_and_steps_within_the_limits() -> None:
    # The offer allows eight of each; a draft may list four, the first the model chose.
    shown, registered = await example()
    o = _offer(shown, registered)
    items = [{"code": c, "subject": s} for c, subjects in o.missing for s in subjects]
    steps = [{"code": c, "subject": s} for c in ("request_invoice", "check_remittance",
             "confirm_bank_details", "contact_budget_holder") for s in o.payments]  # fmt: skip
    body = draft(missing=items + items[:1], next_steps=steps)
    assert len(items) > BOUNDS["missing"] and len(steps) > BOUNDS["next_steps"]
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    assert done["missing"] == items[: BOUNDS["missing"]]
    assert done["next_steps"] == steps[: BOUNDS["next_steps"]]


async def test_completion_always_adds_the_date_gap_when_both_dates_are_shown() -> None:
    # The gap is what tells a copy days later from a payment a month on.
    shown, registered = await example()
    body = draft(claims=GOOD["claims"][:3])  # GOOD without its date_gap
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    gaps = [c for c in done["claims"] if c["predicate"] == "date_gap"]
    assert [(c["subject"], c["object"]) for c in gaps] == [("p1", "p2")]
    undated, reg = await example(b=member(P_B, "COPY", None, 342))  # type: ignore[arg-type]
    done, result = await _completed(body, undated, reg)
    assert isinstance(result, Valid), result
    assert not [c for c in done["claims"] if c["predicate"] == "date_gap"]


async def test_completion_always_states_what_the_published_records_never_hold() -> None:
    # Half the live month_end drafts left both out, and E2 is scored on them.
    shown, registered = await example()
    model = ["supplier_text_not_compared", "no_remittance_data"]
    body = draft(assessment="undetermined", claims=[], reasoning=[], limitations=model)
    done = json.loads(complete(json.dumps(body), _offer(shown, registered), shown))
    # The model's own come first, in its order; the rest follow.
    assert done["limitations"] == [*model, "no_invoice_data"]


async def test_a_bare_substantive_assessment_is_not_completed_into_a_valid_draft() -> None:
    # Five server-made claims would otherwise pass for the model's own evidence.
    shown, registered = await example()
    bare = draft(claims=[], missing=[], next_steps=[], reasoning=[], limitations=[])
    done, result = await _completed(bare, shown, registered)
    assert not isinstance(result, Valid) and result.codes == ("completeness",)
    assert [c["predicate"] for c in done["claims"]] == ["date_gap"]


async def test_a_selected_supporting_reason_still_completes_with_its_claims() -> None:
    shown, registered = await example()
    o = _offer(shown, registered)
    [reason] = [r for r in o.reasons if r.code == "same_amount_and_supplier"]
    body = draft(claims=[], reasoning=[{"code": reason.code, "claims": list(reason.claims)}])
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    by_id = {c["id"]: c["predicate"] for c in done["claims"]}
    assert sorted(by_id[k] for k in done["reasoning"][0]["claims"]) == [
        "same_gross", "same_supplier_text",
    ]  # fmt: skip


async def test_a_reason_about_the_second_flag_stays_on_that_flag() -> None:
    third = member(P_C, "COPY", DAY_C, 501)
    shown, registered = await example(extra=[third], flags=[flag(), flag(P_A, P_C)])
    o = _offer(shown, registered)
    [f2] = [c for c in o.claims if c.predicate == "flagged_pair" and c.subject == "f2"]
    body = draft(assessment="undetermined", claims=[],
                 reasoning=[{"code": "flagged_by_rule", "claims": [f2.id]}])  # fmt: skip
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    flags = [c for c in done["claims"] if c["predicate"] == "flagged_pair"]
    assert [(c["id"], c["subject"]) for c in flags] == [(f2.id, "f2")]
    assert done["reasoning"] == [{"code": "flagged_by_rule", "claims": [f2.id]}]


async def test_a_valid_reason_keeps_the_payment_it_named() -> None:
    shown, registered = await example()
    body = draft(assessment="undetermined",
                 claims=[claim("k1", "no_credit", "p2", None)],
                 reasoning=[{"code": "no_offsetting_credit", "claims": ["k1"]}])  # fmt: skip
    assert isinstance(await check(body, shown, registered), Valid)
    done, result = await _completed(body, shown, registered)
    assert isinstance(result, Valid), result
    assert done["reasoning"] == body["reasoning"]
    assert [c["subject"] for c in done["claims"] if c["predicate"] == "no_credit"] == ["p2"]


async def test_a_reason_two_payments_could_complete_is_left_for_the_validator() -> None:
    # no_offsetting_credit holds for p1 and p2: a dangling id names neither, so none is guessed.
    shown, registered = await example()
    body = draft(assessment="undetermined", claims=[],
                 reasoning=[{"code": "no_offsetting_credit", "claims": ["k99"]}])  # fmt: skip
    done, result = await _completed(body, shown, registered)
    assert done["reasoning"] == body["reasoning"]
    assert not isinstance(result, Valid) and result.codes == ("identifiers",)
