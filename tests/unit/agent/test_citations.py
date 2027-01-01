"""``draft/3``, its validator and the server's rendering, on SPA-23's worked example.

Every sentence a reader sees is the server's, filled from the values the producing
request showed. The model chooses only closed codes, refs and claim ids; the server derives
what each claim cites and recomputes it on the displayed values before anything is rendered.
"""

import copy
import hashlib
import json
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from spa.agent.citations import Invalid, Valid, diagnose, validate
from spa.agent.draft import (
    BOUNDS,
    DRAFT_SCHEMA,
    PAIR_PATHS,
    PREDICATES,
    SUBJECT_LETTER,
    citations,
    parse,
)
from spa.agent.pack import ModelInputManifest, Pack, Refs, manifest, pack
from spa.agent.render import render
from spa.app.ai import ScreenedContext, screen_untrusted
from spa.domain.evidence import Evidence
from spa.testing.ai_fake import FakePii, FakeShield
from tests.unit.agent.example import P_A, P_B, P_C, RUN, TENANT, case, flag, member

DAY_A, DAY_B, DAY_C = date(2026, 11, 3), date(2026, 11, 10), date(2026, 11, 17)
STATUS = "REVIEW_REQUIRED"


def claim(k: str, predicate: str, subject: str, obj: str | None) -> dict[str, Any]:
    """A claim as the model writes it: no field names, which the server derives."""
    return {"id": k, "predicate": predicate, "subject": subject, "object": obj}


def flagged(k: str, f: str = "f1") -> dict[str, Any]:
    return claim(k, "flagged_pair", f, None)


SAME_GROSS = claim("k1", "same_gross", "p1", "p2")
SAME_NAME = claim("k2", "same_supplier_text", "p1", "p2")
FLAGGED = flagged("k3")
GAP = claim("k4", "date_gap", "p1", "p2")
GOOD: dict[str, Any] = {
    "assessment": "possible_duplicate",
    "claims": [SAME_GROSS, SAME_NAME, FLAGGED, GAP],
    "missing": [{"code": "invoice_reference", "subject": "p2"}],
    "next_steps": [{"code": "request_invoice", "subject": "p2"}],
    "reasoning": [
        {"code": "same_amount_and_supplier", "claims": ["k1", "k2"]},
        {"code": "flagged_by_rule", "claims": ["k3"]},
    ],
    "limitations": [],
}


def draft(**changes: Any) -> dict[str, Any]:
    """The good draft with fields replaced."""
    found = copy.deepcopy(GOOD)
    found.update(changes)
    return found


async def _shown(built: Pack, request_no: int = 1, run: UUID = RUN) -> ModelInputManifest:
    screened = await screen_untrusted(FakeShield(), FakePii(), TENANT, "", built.texts)
    assert isinstance(screened, ScreenedContext), screened
    return manifest(run, request_no, built, screened)


async def example(
    b: Evidence | None = None,
    extra: list[Evidence] | None = None,
    flags: list[Evidence] | None = None,
) -> tuple[ModelInputManifest, dict[str, Evidence]]:
    """The worked example (or a variant): one request's manifest and the run's registry."""
    members = [member(P_A, "ORIGINAL", DAY_A, 118), b or member(P_B, "COPY", DAY_B, 342)]
    members += extra or []
    shown_flags = flags or [flag()]
    c = case(len(members))
    built = pack(c, members, shown_flags, Refs())
    assert isinstance(built, Pack), built
    registered = {e.evidence_id: e for e in (c, *members, *shown_flags)}
    return await _shown(built), registered


async def check(
    body: dict[str, Any] | str,
    shown: ModelInputManifest | None = None,
    registered: dict[str, Evidence] | None = None,
    *,
    request_no: int = 1,
    manifests: dict[int, ModelInputManifest] | None = None,
) -> Valid | Invalid:
    if shown is None or registered is None:
        shown, registered = await example()
    raw = body if isinstance(body, str) else json.dumps(body)
    return validate(
        raw, run_id=RUN, request_no=request_no, manifests=manifests or {1: shown},
        registered=registered, status=STATUS,
    )  # fmt: skip


def failed(result: Valid | Invalid, *codes: str) -> None:
    assert isinstance(result, Invalid), result
    assert result.codes == codes, result.codes


# --- The two sentences, the self-pair, the third member, a valid explanation --------


async def test_free_text_sentences_are_refused_by_the_schema() -> None:
    for sentence in ("The later payment was nine thousand pounds.",
                     "The supplier owns the recipient."):  # fmt: skip
        attached = draft(claims=[{**SAME_GROSS, "text": sentence}, SAME_NAME, FLAGGED, GAP])
        failed(await check(attached), "schema")
        as_code = draft(limitations=[sentence])
        failed(await check(as_code), "schema")
        as_predicate = draft(claims=[{**SAME_GROSS, "predicate": sentence}, SAME_NAME, FLAGGED])
        failed(await check(as_predicate), "schema")


async def test_the_parser_enforces_the_forms_and_limits_the_schema_does_not_offer() -> None:
    item = {"code": "invoice_reference", "subject": "p2"}
    step = {"code": "request_invoice", "subject": "p2"}
    reason = {"code": "flagged_by_rule", "claims": ["k3"]}
    for wrong in (
        {"claims": [{**SAME_GROSS, "id": "claim1"}]},
        {"claims": [{**SAME_GROSS, "subject": "payment 1"}]},
        {"claims": [{**SAME_GROSS, "values": [{"ref": "p1", "path": "gross"}]}]},
        {"claims": [{**GAP, "id": f"k{n}"} for n in range(BOUNDS["claims"] + 1)]},
        {"missing": [item] * (BOUNDS["missing"] + 1)},
        {"next_steps": [step] * (BOUNDS["next_steps"] + 1)},
        {"reasoning": [reason] * (BOUNDS["reasoning"] + 1)},
        {"reasoning": [{**reason, "claims": []}]},
        {"reasoning": [{**reason, "claims": ["k1", "k2", "k3"]}]},
        {"limitations": ["no_invoice_data"] * (BOUNDS["limitations"] + 1)},
    ):
        failed(await check(draft(**wrong)), "schema")


async def test_self_pair_comparison_fails() -> None:
    self_pair = claim("k1", "same_gross", "p1", "p1")
    failed(await check(draft(claims=[self_pair, SAME_NAME, FLAGGED, GAP])), "pair")


async def test_unrelated_third_member_comparison_fails() -> None:
    third = member(P_C, "COPY", DAY_C, 501)
    shown, registered = await example(extra=[third])
    with_third = claim("k1", "same_gross", "p1", "p3")  # equal, but not a flag pair
    result = await check(draft(claims=[with_third, SAME_NAME, FLAGGED, GAP]), shown, registered)
    failed(result, "pair")


async def test_each_rendered_claim_names_its_stance_and_what_it_links_to() -> None:
    status = claim("k5", "case_status", "c1", None)
    result = await check(draft(claims=[SAME_GROSS, SAME_NAME, FLAGGED, GAP, status]))
    assert isinstance(result, Valid), result
    assert [(c["id"], c["stance"], c["target"]) for c in render(result).claims] == [
        ("k1", "supports", "members"),
        ("k2", "supports", "members"),
        ("k3", "supports", "flag"),
        ("k4", "context", "members"),
        ("k5", "context", "case"),
    ]


async def test_valid_reasoning_renders_the_server_explanation() -> None:
    result = await check(GOOD)
    assert isinstance(result, Valid), result
    rendered = render(result)
    assert [r["sentence"] for r in rendered.reasoning] == [
        "Both payments have the same gross amount and the same published supplier name.",
        "The duplicate rule flagged this pair.",
    ]
    assert [r["claims"] for r in rendered.reasoning] == [["k1", "k2"], ["k3"]]


# --- The worked example and the model's values -------------------------------------------


async def test_worked_example_permitted_claims_pass_and_render_server_values() -> None:
    result = await check(GOOD)
    assert isinstance(result, Valid), result
    rendered = render(result)
    sentences = {c["id"]: c["sentence"] for c in rendered.claims}
    assert sentences == {
        "k1": f"Payment {P_A} and payment {P_B} have the same gross amount, £1,250.00.",
        "k2": f"Payment {P_A} and payment {P_B} have the same published supplier name.",
        "k3": f"The duplicate rule (same supplier reference) flagged payment {P_A} "
        f"and payment {P_B}.",
        "k4": f"Payment {P_B} (2026-11-10) is 7 days after payment {P_A} (2026-11-03).",
    }
    assert {c["id"]: c["payments"] for c in rendered.claims}["k2"] == [str(P_A), str(P_B)]
    assert rendered.assessment == "possible_duplicate"
    assert rendered.missing == [
        {
            "code": "invoice_reference",
            "label": "Invoice reference",
            "payment": str(P_B),
            "payments": [str(P_B)],
        }
    ]
    assert rendered.next_steps == [
        {
            "code": "request_invoice",
            "label": "Request the invoice",
            "payment": str(P_B),
            "payments": [str(P_B)],
        }
    ]
    assert "Avery" not in json.dumps(rendered.as_json())  # supplier text is never rendered


async def test_later_payment_value_cannot_be_asserted_by_the_model() -> None:
    # Both grosses are £1,250.00: a claim that they differ is false.
    differs = claim("k1", "different_gross", "p1", "p2")
    failed(await check(draft(claims=[differs, SAME_NAME, FLAGGED, GAP])), "truth")
    # And no field can carry £9,999 for the later payment.
    carried = {**SAME_GROSS, "value": 999900}
    failed(await check(draft(claims=[carried, SAME_NAME, FLAGGED, GAP])), "schema")


async def test_reasoning_code_with_incompatible_or_extra_claims_fails() -> None:
    for cited in (["k1", "k3"], ["k1"], ["k1", "k2", "k4"]):
        reasoning = [{"code": "same_amount_and_supplier", "claims": cited[:2]}]
        if len(cited) > 2:
            reasoning = [{"code": "flagged_by_rule", "claims": ["k3", "k4"]}]
        result = await check(draft(reasoning=reasoning))
        failed(result, "reasoning")


async def test_dangling_or_duplicate_claim_ids_fail() -> None:
    dangling = draft(reasoning=[{"code": "flagged_by_rule", "claims": ["k9"]}])
    failed(await check(dangling), "identifiers")
    duplicate = draft(claims=[SAME_GROSS, {**SAME_NAME, "id": "k1"}, FLAGGED, GAP])
    failed(await check(duplicate), "identifiers")
    twice = draft(reasoning=[{"code": "same_amount_and_supplier", "claims": ["k1", "k1"]}])
    failed(await check(twice), "identifiers")
    repeated = draft(reasoning=[{"code": "flagged_by_rule", "claims": ["k3"]}] * 2)
    failed(await check(repeated), "identifiers")


def test_the_server_derives_what_each_claim_cites() -> None:
    # The model names no field, so it can never cite one it wasn't shown.
    everything = [
        claim("k1", "different_source_period", "p1", "p2"), flagged("k2"),
        claim("k3", "no_credit", "p2", None), claim("k4", "credit_matched", "p1", None),
    ]  # fmt: skip
    found = [citations(c) for c in parse(json.dumps(draft(claims=everything))).claims]
    assert found == [
        (("p1", "source"), ("p2", "source"), ("p1", "period"), ("p2", "period")),
        (("f1", "earlier"), ("f1", "later")),
        (("p2", "reversal"),),
        (("p1", "reversal"),),
    ]


async def test_every_field_a_claim_can_cite_is_shown() -> None:
    # Whatever claim the model may make about shown refs, visibility can't be what refuses it.
    shown, registered = await example()
    for predicate in PREDICATES:
        obj = "p2" if predicate in PAIR_PATHS else None
        subject = f"{SUBJECT_LETTER[predicate]}1"
        body = draft(claims=[claim("k1", predicate, subject, obj)], reasoning=[])
        result = await check(body, shown, registered)
        assert isinstance(result, Valid) or result.codes != ("visibility",), predicate


async def test_a_swapped_pair_fails() -> None:
    swapped = claim("k1", "same_gross", "p2", "p1")  # later as earlier
    failed(await check(draft(claims=[swapped, SAME_NAME, FLAGGED, GAP])), "pair")


async def test_a_single_claim_named_like_a_pair_fails_with_its_own_code() -> None:
    # flagged_pair is about two payments, but its subject is the flag and it has no object.
    for wrong, code in (
        ({**FLAGGED, "subject": "p1", "object": "p2"}, "subject"),
        ({**FLAGGED, "object": "p2"}, "object"),
        ({**FLAGGED, "subject": "p1"}, "subject"),
        ({**FLAGGED, "predicate": "same_gross", "subject": "p1"}, "object"),
        ({**FLAGGED, "predicate": "same_gross", "object": "p2"}, "subject"),
    ):
        body = draft(claims=[SAME_NAME, GAP, {**wrong, "id": "k9"}], reasoning=[])
        failed(await check(body), code)


def _allowed(schema: dict[str, Any], value: Any) -> bool:
    """Whether ``value`` fits the schema by what strict mode enforces: types, enums, anyOf."""
    if "anyOf" in schema:
        return any(_allowed(s, value) for s in schema["anyOf"])
    if schema["type"] == "object":
        props = schema["properties"]
        return set(value) == set(props) and all(_allowed(props[k], v) for k, v in value.items())
    if schema["type"] == "array":
        return all(_allowed(schema["items"], v) for v in value)
    if schema["type"] == "null":
        return value is None
    return isinstance(value, str) and value in schema.get("enum", [value])


def test_the_offered_schema_refuses_a_claim_of_the_wrong_shape() -> None:
    assert _allowed(DRAFT_SCHEMA, GOOD)
    no_credit = claim("k5", "no_credit", "p2", None)
    severity = claim("k6", "case_severity", "c1", None)
    assert _allowed(DRAFT_SCHEMA, draft(claims=[no_credit, severity]))
    for wrong in (
        {**FLAGGED, "object": "p2"},
        {**SAME_GROSS, "object": None},
        {**SAME_GROSS, "values": [{"ref": "p1", "path": "gross"}]},
    ):
        assert not _allowed(DRAFT_SCHEMA, draft(claims=[wrong])), wrong


def test_the_offered_schema_covers_every_claim_within_azures_limits() -> None:
    def walk(schema: dict[str, Any], depth: int) -> tuple[int, int]:
        """Object properties in total, and the deepest object."""
        inner = [(s, depth) for s in schema.get("anyOf", [])]
        if schema.get("type") == "array":
            inner.append((schema["items"], depth))
        props = schema.get("properties", {})
        inner += [(s, depth + 1) for s in props.values()]
        found = [walk(s, d) for s, d in inner]
        return len(props) + sum(n for n, _ in found), max([depth, *(d for _, d in found)])

    properties, depth = walk(DRAFT_SCHEMA, 0)
    assert properties <= 100 and depth <= 5
    variants = DRAFT_SCHEMA["properties"]["claims"]["items"]["anyOf"]
    offered = [p for v in variants for p in v["properties"]["predicate"]["enum"]]
    assert sorted(offered) == sorted(PREDICATES)  # each in exactly one variant
    assert all(next(iter(v["properties"])) == "predicate" for v in variants)


# --- Source and visibility --------------------------------------------------------------


async def test_forged_unregistered_or_unsealed_evidence_fails() -> None:
    shown, registered = await example()
    b_id = next(e.evidence_id for e in shown.entries if e.ref == "p2")
    unregistered = {k: v for k, v in registered.items() if k != b_id}
    failed(await check(GOOD, shown, unregistered), "source")
    tampered = dict(registered)
    tampered[b_id] = replace(registered[b_id], fields={**registered[b_id].fields, "gross": 1})
    failed(await check(GOOD, shown, tampered), "source")


async def test_foreign_run_or_request_fails() -> None:
    shown, registered = await example()
    foreign = replace(shown, run_id=uuid4())
    failed(await check(GOOD, foreign, registered), "visibility")
    failed(await check(GOOD, shown, registered, request_no=2, manifests={1: shown}), "visibility")


async def test_earlier_only_field_fails_for_an_a5_draft() -> None:
    first, registered = await example()
    second = replace(
        first, request_no=2,
        entries=tuple(e for e in first.entries if (e.ref, e.path) != ("p2", "gross")),
    )  # fmt: skip
    both = {1: first, 2: second}
    failed(await check(GOOD, first, registered, request_no=2, manifests=both), "visibility")
    assert isinstance(await check(GOOD, first, registered, manifests=both), Valid)


async def test_unseen_field_and_unseen_registered_row_fail() -> None:
    shown, registered = await example()
    unseen = replace(shown, entries=tuple(e for e in shown.entries if e.path != "date"))
    failed(await check(GOOD, unseen, registered), "visibility")
    third = member(P_C, "COPY", DAY_C, 501)
    registered[third.evidence_id] = third  # released in the run, never shown
    about_third = draft(missing=[{"code": "invoice_reference", "subject": "p3"}])
    failed(await check(about_third, shown, registered), "visibility")


# --- Truth, completeness and stance ----------------------------------------------------


async def test_credit_claims_hold_only_for_the_shown_reversal() -> None:
    credit, no_credit = (claim("k5", p, "p2", None) for p in ("credit_matched", "no_credit"))
    for reversal, holds in (("NONE", no_credit), ("MATCHED", credit), ("UNKNOWN", None)):
        shown, registered = await example(
            b=member(P_B, "COPY", DAY_B, 342, reversal_status=reversal)
        )
        for one in (credit, no_credit):
            result = await check(draft(claims=[*GOOD["claims"], one]), shown, registered)
            if one is holds:
                assert isinstance(result, Valid), (reversal, one, result)
            else:
                failed(result, "truth")


async def test_missing_naming_a_present_fact_fails() -> None:
    present = draft(missing=[{"code": "payment_date", "subject": "p1"}])
    failed(await check(present), "missing_present")


async def test_substantive_assessment_without_evidence_fails() -> None:
    context_only = draft(claims=[GAP], reasoning=[])
    failed(await check(context_only), "completeness")
    legitimate = draft(assessment="likely_legitimate")  # supporting claims only
    failed(await check(legitimate), "completeness")
    empty = draft(assessment="undetermined", claims=[], reasoning=[], missing=[], limitations=[])
    failed(await check(empty), "completeness")
    assert isinstance(await check(draft(assessment="undetermined")), Valid)


async def test_one_sided_draft_fails_when_an_opposing_signal_exists() -> None:
    b = member(P_B, "COPY", DAY_B, 342, gross=999900)
    shown, registered = await example(b=b)
    one_sided = draft(claims=[SAME_NAME, FLAGGED], reasoning=[
        {"code": "flagged_by_rule", "claims": ["k3"]}])  # fmt: skip
    failed(await check(one_sided, shown, registered), "one_sided")
    differs = claim("k1", "different_gross", "p1", "p2")
    honest = draft(claims=[differs, SAME_NAME, FLAGGED], reasoning=[
        {"code": "flagged_by_rule", "claims": ["k3"]}])  # fmt: skip
    assert isinstance(await check(honest, shown, registered), Valid)


async def test_opposing_signals_are_derived_for_the_claimed_pair() -> None:
    c = member(P_C, "COPY", DAY_C, 501, gross=999900)
    second_flag = flag(P_A, P_C)
    shown, registered = await example(extra=[c], flags=[flag(), second_flag])
    # The differing amount belongs to the other pair: this draft is not one-sided.
    assert isinstance(await check(GOOD, shown, registered), Valid)
    on_other = draft(
        claims=[
            claim("k1", "same_supplier_text", "p1", "p3"),
            flagged("k3", "f2"),
        ],
        reasoning=[{"code": "flagged_by_rule", "claims": ["k3"]}],
    )
    failed(await check(on_other, shown, registered), "one_sided")


async def test_case_status_renders_from_the_binding_snapshot() -> None:
    status = claim("k5", "case_status", "c1", None)
    result = await check(draft(claims=[*GOOD["claims"], status]))
    assert isinstance(result, Valid), result
    assert render(result).claims[-1]["sentence"] == "The case status is review required."


async def test_failed_candidate_keeps_codes_and_digests_only() -> None:
    raw = json.dumps(draft(claims=[{**SAME_GROSS, "text": "The supplier owns the recipient."}]))
    result = await check(raw)
    assert isinstance(result, Invalid)
    assert result.codes == ("schema",)
    assert result.digest == hashlib.sha256(raw.encode()).hexdigest()
    assert "supplier" not in repr(result) and "supplier" not in str(result.__slots__)


async def test_a_refused_draft_names_the_claim_or_item_that_failed() -> None:
    def at(result: Valid | Invalid) -> tuple[tuple[str, ...], str | None]:
        assert isinstance(result, Invalid), result
        return result.codes, result.at

    self_pair = claim("k1", "same_gross", "p1", "p1")
    assert at(await check(draft(claims=[self_pair, SAME_NAME, FLAGGED, GAP]))) == (("pair",), "k1")
    no_credit = claim("k5", "credit_matched", "p2", None)  # p2's reversal is NONE
    assert at(await check(draft(claims=[*GOOD["claims"], no_credit]))) == (("truth",), "k5")
    present = draft(missing=[{"code": "payment_date", "subject": "p1"}])
    assert at(await check(present)) == (("missing_present",), "missing[0]")
    wrong = draft(reasoning=[GOOD["reasoning"][0], {"code": "same_amount_and_supplier",
                                                    "claims": ["k1", "k3"]}])  # fmt: skip
    assert at(await check(wrong)) == (("reasoning",), "reasoning[1]")
    # A whole-draft rule names no single place; off-schema text has no places at all.
    assert at(await check(draft(claims=[GAP], reasoning=[]))) == (("completeness",), None)
    assert at(await check("not json")) == (("schema",), None)


async def test_source_sentences_never_claim_file_identity() -> None:
    same = claim("k5", "same_source_period", "p1", "p2")
    result = await check(draft(claims=[*GOOD["claims"], same]))
    assert isinstance(result, Valid), result
    sentence = render(result).claims[-1]["sentence"]
    assert "same source and period" in sentence and "file" not in sentence.lower()
    other = member(P_B, "COPY", DAY_B, 342, period=date(2026, 12, 1))
    shown, registered = await example(b=other)
    differs = claim("k5", "different_source_period", "p1", "p2")
    honest = draft(claims=[*GOOD["claims"], differs])
    result = await check(honest, shown, registered)
    assert isinstance(result, Valid), result
    sentence = render(result).claims[-1]["sentence"]
    assert "different sources or periods" in sentence and "file" not in sentence.lower()


# --- Contradictory labels ---------------------------------------------------------------


async def test_supplier_non_comparison_limitation_beside_a_supplier_claim_fails() -> None:
    failed(await check(draft(limitations=["supplier_text_not_compared"])), "truth")
    other = member(P_B, "COPY", DAY_B, 342, name="Other Trading Ltd")
    shown, registered = await example(b=other)
    differs = claim("k2", "different_supplier_text", "p1", "p2")
    honest = draft(
        claims=[SAME_GROSS, differs, FLAGGED, GAP],
        reasoning=[{"code": "flagged_by_rule", "claims": ["k3"]}],
    )
    assert isinstance(await check(honest, shown, registered), Valid)
    contradicted = {**honest, "limitations": ["supplier_text_not_compared"]}
    failed(await check(contradicted, shown, registered), "truth")


async def test_payment_missing_field_needs_a_payment_subject() -> None:
    for code, subject in (("payment_date", "c1"), ("credit_status", "f1")):
        failed(await check(draft(missing=[{"code": code, "subject": subject}])), "missing_subject")
    present = draft(missing=[{"code": "payment_date", "subject": "p2"}])
    failed(await check(present), "missing_present")
    assert isinstance(await check(GOOD), Valid)


# --- Evidence and money binding ---------------------------------------------------------


def _changed(shown: ModelInputManifest, *at: tuple[str, str], **changes: Any) -> ModelInputManifest:
    """The manifest with the entries at ``at`` changed."""
    entries = tuple(replace(e, **changes) if (e.ref, e.path) in at else e for e in shown.entries)
    return replace(shown, entries=entries)


async def test_cited_value_bound_to_another_or_unregistered_evidence_fails() -> None:
    shown, registered = await example()
    p1_id = next(e.evidence_id for e in shown.entries if e.ref == "p1")
    for evidence_id in (p1_id, "ev1:" + "0" * 64):
        rebound = _changed(shown, ("p2", "gross"), evidence_id=evidence_id)
        failed(await check(GOOD, rebound, registered), "source")


async def test_money_value_with_a_wrong_type_or_unit_fails() -> None:
    shown, registered = await example()
    failed(await check(GOOD, _changed(shown, ("p2", "gross"), unit="USD"), registered), "truth")
    failed(await check(GOOD, _changed(shown, ("p2", "gross"), type="int"), registered), "truth")


async def test_money_value_displayed_unlike_its_sealed_source_fails() -> None:
    shown, registered = await example()
    inflated = _changed(shown, ("p1", "gross"), ("p2", "gross"), displayed=999900)
    failed(await check(GOOD, inflated, registered), "source")


async def test_payment_rendering_needs_names_registered_endpoints() -> None:
    shown, registered = await example()
    p2_id = next(e.evidence_id for e in shown.entries if e.ref == "p2")
    without_p2 = {k: v for k, v in registered.items() if k != p2_id}
    flag_only = draft(claims=[FLAGGED], reasoning=[], missing=[], next_steps=[])
    result = await check(flag_only, shown, registered)
    assert isinstance(result, Valid), result
    assert render(result).claims[0]["payments"] == [str(P_A), str(P_B)]
    failed(await check(flag_only, shown, without_p2), "source")
    item_only = draft(assessment="undetermined", claims=[], reasoning=[], next_steps=[])
    assert isinstance(await check(item_only, shown, registered), Valid)
    failed(await check(item_only, shown, without_p2), "source")


async def test_items_name_the_payments_their_subject_stands_for() -> None:
    # Two flags of one case: the same code about each must not read as one line.
    third = member(P_C, "COPY", DAY_C, 501)
    shown, registered = await example(extra=[third], flags=[flag(), flag(P_A, P_C)])
    items = [
        {"code": "invoice_reference", "subject": "f1"},
        {"code": "invoice_reference", "subject": "f2"},
        {"code": "invoice_reference", "subject": "p2"},
        {"code": "purchase_order", "subject": "c1"},
    ]
    result = await check(draft(missing=items), shown, registered)
    assert isinstance(result, Valid), result
    rendered = render(result).missing
    assert [m["payments"] for m in rendered] == [
        [str(P_A), str(P_B)], [str(P_A), str(P_C)], [str(P_B)], [],
    ]  # fmt: skip
    assert [m["payment"] for m in rendered] == [None, None, str(P_B), None]  # unchanged


async def test_diagnosis_lists_every_failing_claim_item_and_rule_beyond_the_first() -> None:
    shown, registered = await example(b=member(P_B, "COPY", DAY_B, 342, gross=999900))
    credit = claim("k5", "credit_matched", "p2", None)  # p2's reversal is NONE
    body = json.dumps(draft(
        claims=[claim("k1", "same_gross", "p1", "p1"), SAME_NAME, FLAGGED, credit],
        missing=[{"code": "payment_date", "subject": "p1"}],
        reasoning=[{"code": "flagged_by_rule", "claims": ["k3"]}],
    ))  # fmt: skip
    found = diagnose(body, run_id=RUN, request_no=1, manifests={1: shown},
                     registered=registered, status=STATUS)  # fmt: skip
    # validate stops at k1's pair; the diagnosis also finds k5, the item and the missing
    # opposing different_gross signal.
    assert found == (("pair", "k1"), ("truth", "k5"), ("missing_present", "missing[0]"),
                     ("one_sided", None))  # fmt: skip
    failed(await check(body, shown, registered), "pair")
    assert diagnose("not json", run_id=RUN, request_no=1, manifests={1: shown},
                    registered=registered, status=STATUS) == (("schema", None),)  # fmt: skip
    shown, registered = await example()
    assert diagnose(json.dumps(GOOD), run_id=RUN, request_no=1, manifests={1: shown},
                    registered=registered, status=STATUS) == ()  # fmt: skip


async def test_diagnosis_reports_each_independent_reasoning_failure_at_its_index() -> None:
    shown, registered = await example()
    wrong = draft(reasoning=[
        {"code": "amount_differs", "claims": ["k1"]},  # cites same_gross
        {"code": "supplier_differs", "claims": ["k2"]},  # cites same_supplier_text
    ])  # fmt: skip
    checks = diagnose(json.dumps(wrong), run_id=RUN, request_no=1, manifests={1: shown},
                      registered=registered, status=STATUS)  # fmt: skip
    assert [c for c in checks if c[0] == "reasoning"] == [
        ("reasoning", "reasoning[0]"), ("reasoning", "reasoning[1]"),
    ]  # fmt: skip
    # A dangling id in one reason doesn't hide the other's failure.
    dangling = draft(reasoning=[
        {"code": "flagged_by_rule", "claims": ["k99"]},
        {"code": "supplier_differs", "claims": ["k2"]},
    ])  # fmt: skip
    checks = diagnose(json.dumps(dangling), run_id=RUN, request_no=1, manifests={1: shown},
                      registered=registered, status=STATUS)  # fmt: skip
    assert ("identifiers", "reasoning[0]") in checks
    assert ("reasoning", "reasoning[1]") in checks
