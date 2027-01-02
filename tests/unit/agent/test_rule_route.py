"""The rule route: one forced ``find_rule`` lookup, then a draft citing what it found.

The lookup takes a closed topic and an issued payment ref; the clause text stays on the
server, which renders it with its version window and label. An empty lookup is the
explicit gap: the draft states it and still rests on the payment facts.
"""

import json
from datetime import date
from typing import Any

import pytest

from spa.adapters.metered import CHAT_PATH
from spa.agent.citations import Invalid, Valid, validate
from spa.agent.draft import LIMITATIONS, PROCEDURE_GAP
from spa.agent.offer import complete, offer
from spa.agent.pack import ModelInputManifest, Pack, Refs, pack
from spa.agent.prompts import RULE
from spa.agent.runner import RunOutput
from spa.domain.evidence import Evidence
from spa.domain.rules import TOPICS
from spa.domain.states import InvestigationState
from tests.unit.agent.example import P_A, P_B, RUN, case, clause, flag, member
from tests.unit.agent.memory import MemoryReads, rule_row
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD, STATUS, _shown, claim

DRAFTED, INCOMPLETE = InvestigationState.DRAFTED, InvestigationState.INCOMPLETE
FIND = '{"payment_ref":"p2","topic":"duplicate_recovery"}'


def _closed(out: RunOutput, state: InvestigationState, code: str | None) -> None:
    assert (out.state, out.code) == (state, code), (out.state, out.code, out.failure_codes)


def _find(arguments: str = FIND) -> dict[str, Any]:
    return calls(tool_call("find_rule", arguments))


# --- The runner ---------------------------------------------------------------------------


async def test_call_1_forces_one_find_rule_with_a_closed_topic() -> None:
    r = await rig(_find(), answer(GOOD))
    _closed(await r.run(RULE), DRAFTED, None)
    first, second = r.sent(CHAT_PATH)
    [tool] = first["tools"]
    assert tool["function"]["name"] == "find_rule"
    assert tool["function"]["parameters"]["properties"]["topic"]["enum"] == list(TOPICS)
    assert first["tool_choice"] == {"type": "function", "function": {"name": "find_rule"}}
    assert first["parallel_tool_calls"] is False
    assert "tools" not in second and second["response_format"]["json_schema"]["strict"] is True


async def test_the_lookup_runs_the_topics_fixed_query_for_the_resolved_payment() -> None:
    reads = MemoryReads()
    r = await rig(_find(), answer(GOOD), reads=reads)
    out = await r.run(RULE)
    _closed(out, DRAFTED, None)
    [args] = [a for t, a in reads.reads if t == "find_rule"]
    assert args["payment_id"] == P_B and args["topic"] == "duplicate_recovery"
    assert args["query"] == TOPICS["duplicate_recovery"]  # the server's text, never the model's
    assert out.usage.model_calls == 2 and out.usage.tool_calls == 4
    assert [e.source_binding["clause_id"] for e in out.rules] == ["P5"]


async def test_a_found_rule_is_cited_and_rendered_from_the_sealed_row_only() -> None:
    r = await rig(_find(), answer(GOOD))
    out = await r.run(RULE)
    _closed(out, DRAFTED, None)
    assert out.candidate is not None
    [rule] = [c for c in out.candidate.claims if c["target"] == "rule"]
    assert rule["predicate"] == "rule_in_force" and rule["stance"] == "context"
    assert rule["payments"] == [str(P_B)]
    detail = rule["rule"]
    assert detail["corpus"] == "synthetic" and detail["clause_id"] == "P5"
    assert detail["text"].startswith("Start recovery within 14 days")
    assert "Not any council's policy" in detail["label"]
    assert (detail["effective_from"], detail["effective_to"]) == ("2026-10-01", None)
    assert "synthetic rule in force for payment" in rule["sentence"]
    assert PROCEDURE_GAP not in [x["code"] for x in out.candidate.limitations]
    kinds = sorted({g.kind for g in out.candidate.registrations})
    assert kinds == ["case", "clause", "flag", "member"]
    # The clause's text is the server's to show: no chat request carried it.
    assert all("Start recovery" not in json.dumps(b) for b in r.sent(CHAT_PATH))


async def test_request_2_shows_the_rule_as_typed_facts_under_an_r_ref() -> None:
    r = await rig(_find(), answer(GOOD))
    out = await r.run(RULE)
    assert out.manifest is not None and out.manifest.request_no == 2
    paths = {e.path: e.displayed for e in out.manifest.entries if e.ref == "r1"}
    assert paths == {
        "topic": "duplicate_recovery", "payment": "p2", "rank": 1, "corpus": "SYNTHETIC",
        "version": 2, "effective_from": "2026-10-01", "effective_to": None,
    }  # fmt: skip
    facts = r.sent(CHAT_PATH)[1]["messages"][1]["content"]
    assert '"procedure"' in facts and '"r1"' in facts


async def test_no_rule_found_is_the_stated_gap_and_the_draft_rests_on_payment_facts() -> None:
    reads = MemoryReads().with_rows("find_rule", [])
    r = await rig(_find(), answer(GOOD), reads=reads)
    out = await r.run(RULE)
    _closed(out, DRAFTED, None)
    assert out.candidate is not None and out.rules == ()
    codes = [x["code"] for x in out.candidate.limitations]
    assert PROCEDURE_GAP in codes and "no_invoice_data" in codes
    assert not any(c["target"] == "rule" for c in out.candidate.claims)
    assert out.candidate.assessment == "possible_duplicate"
    assert {c["predicate"] for c in out.candidate.claims} >= {"same_gross", "flagged_pair"}


@pytest.mark.parametrize(
    "arguments",
    [
        '{"payment_ref":"p2","topic":"invented_topic"}',
        '{"payment_ref":"p9","topic":"duplicate_recovery"}',
        '{"payment_ref":"f1","topic":"duplicate_recovery"}',
        '{"payment_ref":"p2"}',
        '{"payment_ref":"p2","topic":"duplicate_recovery","query":"anything"}',
        '{"payment_ref":"p2","topic":["duplicate_recovery"]}',
        '{"payment_ref":"p1","topic":"duplicate_recovery"}',
    ],
    ids=["unknown-topic", "unissued", "flag-ref", "no-topic", "extra-key", "list-topic", "earlier"],
)
async def test_a_malformed_lookup_is_refused_before_any_read(arguments: str) -> None:
    reads = MemoryReads()
    r = await rig(_find(arguments), answer(GOOD), reads=reads)
    out = await r.run(RULE)
    _closed(out, INCOMPLETE, "model_malformed")
    assert [t for t, _ in reads.reads if t == "find_rule"] == []
    assert len(r.sent(CHAT_PATH)) == 1


async def test_a_clause_of_another_class_is_refused_and_nothing_is_drafted() -> None:
    # A published rule can never serve a synthetic case, nor the reverse.
    reads = MemoryReads().with_rows("find_rule", [rule_row(provenance="PUBLISHED")])
    r = await rig(_find(), answer(GOOD), reads=reads)
    out = await r.run(RULE)
    _closed(out, INCOMPLETE, "provenance")
    assert out.candidate is None and len(r.sent(CHAT_PATH)) == 1


async def test_skipping_the_lookup_is_malformed() -> None:
    r = await rig(answer(GOOD), answer(GOOD))
    out = await r.run(RULE)
    _closed(out, INCOMPLETE, "model_malformed")
    assert out.candidate is None and out.rules == ()


# --- The validator ------------------------------------------------------------------------


async def _with(
    rules: list[Evidence], lookup: tuple[str, str] | None = ("duplicate_recovery", "p2")
) -> tuple[ModelInputManifest, dict[str, Evidence]]:
    members = [member(P_A, "ORIGINAL", date(2026, 11, 3), 118),
               member(P_B, "COPY", date(2026, 11, 10), 342)]  # fmt: skip
    c, f = case(2), flag()
    built = pack(c, members, [f], Refs(), rules, lookup)
    assert isinstance(built, Pack), built
    registered = {e.evidence_id: e for e in (c, *members, f, *rules)}
    return await _shown(built), registered


def _check(
    body: dict[str, Any], shown: ModelInputManifest, registered: dict[str, Evidence]
) -> Valid | Invalid:
    return validate(json.dumps(body), run_id=RUN, request_no=1, manifests={1: shown},
                    registered=registered, status=STATUS)  # fmt: skip


RULE_CLAIM = claim("k9", "rule_in_force", "r1", None)
LIMITS = ["no_invoice_data", "no_remittance_data"]


async def test_a_cited_rule_in_force_on_the_payment_date_is_valid() -> None:
    shown, registered = await _with([clause()])
    body = {**GOOD, "claims": [*GOOD["claims"], RULE_CLAIM], "limitations": LIMITS}
    assert isinstance(_check(body, shown, registered), Valid)


async def test_a_found_rule_left_uncited_or_the_gap_claimed_over_it_is_refused() -> None:
    shown, registered = await _with([clause()])
    uncited = {**GOOD, "limitations": LIMITS}
    gap = {**GOOD, "claims": [*GOOD["claims"], RULE_CLAIM], "limitations": [PROCEDURE_GAP]}
    for body in (uncited, gap):
        result = _check(body, shown, registered)
        assert isinstance(result, Invalid) and result.codes == ("procedure",), body


async def test_every_found_rule_must_be_cited_not_just_one() -> None:
    shown, registered = await _with(
        [clause(), clause(clause_id="P11", rank=2), clause(clause_id="P12", rank=3)]
    )
    body = {**GOOD, "claims": [*GOOD["claims"], RULE_CLAIM], "limitations": LIMITS}
    result = _check(body, shown, registered)
    assert isinstance(result, Invalid) and result.codes == ("procedure",), result


async def test_the_gap_says_nothing_was_found_not_that_no_rule_exists() -> None:
    # Keyword search finds nothing when no clause matches the topic, even under a rulebook.
    assert LIMITATIONS[PROCEDURE_GAP] == "No procedure rule in force was found for this payment"


async def test_an_empty_lookup_must_state_the_gap_and_no_lookup_may_not() -> None:
    empty, registered = await _with([])
    result = _check({**GOOD, "limitations": LIMITS}, empty, registered)
    assert isinstance(result, Invalid) and result.codes == ("procedure",)
    assert isinstance(_check({**GOOD, "limitations": [PROCEDURE_GAP]}, empty, registered), Valid)
    none, registered = await _with([], lookup=None)
    result = _check({**GOOD, "limitations": [PROCEDURE_GAP]}, none, registered)
    assert isinstance(result, Invalid) and result.codes == ("procedure",)


@pytest.mark.parametrize(
    "changes",
    [
        {"effective_from": date(2026, 11, 11)},  # not yet in force on 10 November
        {"effective_from": date(2025, 4, 1), "effective_to": date(2026, 10, 1)},  # superseded
        {"payment_id": P_A},  # found for another payment than the one its ref shows
    ],
    ids=["future", "superseded", "other-payment"],
)
async def test_a_rule_not_in_force_for_its_payment_is_refused(changes: dict[str, Any]) -> None:
    shown, registered = await _with([clause(**changes)])
    body = {**GOOD, "claims": [*GOOD["claims"], RULE_CLAIM], "limitations": LIMITS}
    result = _check(body, shown, registered)
    assert isinstance(result, Invalid) and result.codes == ("truth",), result


async def test_the_offer_and_completion_add_every_found_rule_and_keep_the_gap() -> None:
    shown, registered = await _with([clause(), clause(clause_id="P11", rank=2)])
    o = offer(shown, manifests={1: shown}, registered=registered, run_id=RUN, request_no=1,
              status=STATUS)  # fmt: skip
    assert [c.subject for c in o.claims if c.predicate == "rule_in_force"] == ["r1", "r2"]
    done = json.loads(complete(json.dumps({**GOOD, "limitations": [PROCEDURE_GAP]}), o, shown))
    assert PROCEDURE_GAP not in done["limitations"]
    assert [c["subject"] for c in done["claims"] if c["predicate"] == "rule_in_force"] == [
        "r1", "r2",
    ]  # fmt: skip
    empty, registered = await _with([])
    o = offer(empty, manifests={1: empty}, registered=registered, run_id=RUN, request_no=1,
              status=STATUS)  # fmt: skip
    chosen = ["single_source_only", "supplier_text_not_compared"]
    done = json.loads(complete(json.dumps({**GOOD, "limitations": chosen}), o, empty))
    # Four fit: the gap and what the records never hold are kept, the model's first choice too.
    assert done["limitations"] == [
        "single_source_only", "no_invoice_data", "no_remittance_data", PROCEDURE_GAP,
    ]  # fmt: skip
