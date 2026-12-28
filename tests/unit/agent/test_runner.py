"""The runner's two routes, on SPA-23's worked example (design §5; AC3, AC7).

A normal run makes one strict-schema draft call with no tools. The A5 run forces one
``member_detail`` lookup, then drafts from request 2. Everything metered goes through the
real transport, the run's gate and the memory ledger.
"""

import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest

from spa.adapters.metered import CHAT_PATH, PII_PATH, SHIELD_PATH
from spa.agent.ports import AgentRefusal, RunBinding
from spa.agent.prompts import A5, DIRECT
from spa.agent.runner import RunOutput
from spa.app.ai import ScreeningAdmission, screening_plan
from spa.domain.states import InvestigationState
from tests.unit.agent.example import NAME, P_B
from tests.unit.agent.memory import MemoryReads, member_row
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD
from tests.unit.ai import fixtures

DRAFTED, INCOMPLETE = InvestigationState.DRAFTED, InvestigationState.INCOMPLETE


@dataclass
class RevokeAt(MemoryReads):
    """Reads whose ``at``-th recheck finds the requester revoked."""

    at: int = 0

    async def recheck(self, scope: RunBinding) -> AgentRefusal | None:
        await super().recheck(scope)
        return AgentRefusal.ACTOR_REVOKED if self.rechecks == self.at else self.refusal


def _closed(out: RunOutput, state: InvestigationState, code: str | None) -> None:
    assert (out.state, out.code) == (state, code), (out.state, out.code, out.failure_codes)


async def test_draft_call_offers_no_tools() -> None:
    r = await rig(answer(GOOD))
    out = await r.run(DIRECT)
    _closed(out, DRAFTED, None)
    [body] = r.sent(CHAT_PATH)
    assert "tools" not in body and "tool_choice" not in body and "parallel_tool_calls" not in body
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["max_completion_tokens"] == 1_000
    assert body["messages"][0]["content"] == DIRECT.text
    assert body["messages"][1]["content"].startswith("<facts>")


async def test_a5_call1_payload_forces_member_detail_with_parallel_tool_calls_false() -> None:
    r = await rig(calls(tool_call()), answer(GOOD))
    _closed(await r.run(A5), DRAFTED, None)
    first, second = r.sent(CHAT_PATH)
    assert [t["function"]["name"] for t in first["tools"]] == ["member_detail"]
    assert first["tool_choice"] == {"type": "function", "function": {"name": "member_detail"}}
    assert first["parallel_tool_calls"] is False
    assert "response_format" not in first
    # Call 2 is tool-free and strict.
    assert "tools" not in second and second["response_format"]["json_schema"]["strict"] is True


async def test_a5_requires_the_lookup_and_a_request_2_draft() -> None:
    reads = MemoryReads()
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    _closed(out, DRAFTED, None)
    assert out.manifest is not None and out.manifest.request_no == 2
    looked_up = [args for template, args in reads.reads if template == "member_detail"]
    assert looked_up == [{"payment_id": P_B}]
    assert out.usage.model_calls == 2 and out.usage.tool_calls == 4


async def test_direct_draft_is_valid_normally_but_fails_the_a5_check() -> None:
    normal = await rig(answer(GOOD))
    _closed(await normal.run(DIRECT), DRAFTED, None)
    a5 = await rig(answer(GOOD), answer(GOOD))
    out = await a5.run(A5)
    _closed(out, INCOMPLETE, "model_malformed")
    assert len(a5.sent(CHAT_PATH)) == 1 and out.candidate is None


@pytest.mark.parametrize(
    "made",
    [
        [tool_call(), tool_call(arguments='{"payment_ref":"p1"}')],  # more than one
        [tool_call("get_case", "{}")],  # another name
        [tool_call(arguments='{"payment_ref":"p9"}')],  # a ref not issued
        [tool_call(arguments='{"payment_ref":"t1"}')],  # a ref of another kind
        [tool_call(arguments='{"payment_ref":2}')],  # invalid arguments
        [tool_call(arguments='{"payment_ref":"p2","template":"case_members"}')],
        [tool_call(arguments="not json")],
    ],
    ids=["two", "other-name", "unissued", "text-ref", "wrong-type", "extra-key", "not-json"],
)
async def test_extra_unknown_or_unissued_tool_calls_are_refused_before_execution(
    made: list[dict[str, Any]],
) -> None:
    reads = MemoryReads()
    r = await rig(calls(*made), answer(GOOD), reads=reads)
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_malformed")
    assert [t for t, _ in reads.reads if t == "member_detail"] == []  # no tool executed
    assert len(r.sent(CHAT_PATH)) == 1 and out.usage.tool_calls == 3


@pytest.mark.parametrize(
    "content",
    ["not json", json.dumps({**GOOD, "summary": "free text"}), json.dumps({"assessment": "x"})],
    ids=["not-json", "extra-field", "missing-fields"],
)
async def test_schema_refusal_is_model_malformed(content: str) -> None:
    r = await rig(answer(content))
    out = await r.run(DIRECT)
    _closed(out, INCOMPLETE, "model_malformed")
    assert out.failure_codes == ("schema",) and out.candidate is None and out.refused is None


async def test_a_citation_failure_is_citation_invalid_with_its_codes() -> None:
    wrong = {**GOOD, "claims": [{**GOOD["claims"][0], "predicate": "different_gross"},
                                *GOOD["claims"][1:]]}  # fmt: skip
    out = await (await rig(answer(wrong))).run(DIRECT)
    _closed(out, INCOMPLETE, "citation_invalid")
    assert out.failure_codes == ("truth",)


async def test_a_refused_synthetic_draft_keeps_the_draft_its_rule_and_where_it_failed() -> None:
    wrong = {**GOOD, "claims": [{**GOOD["claims"][0], "predicate": "different_gross"},
                                *GOOD["claims"][1:]]}  # fmt: skip
    out = await (await rig(answer(wrong))).run(DIRECT)
    # What is kept is the completed draft the validator refused: its reason still cites
    # the false k1, since completion never rewrites a reason the model chose.
    assert out.refused is not None
    assert (out.refused.rule, out.refused.at, out.refused.checks) == (
        "truth",
        "k1",
        (("truth", "k1"), ("reasoning", "reasoning[0]")),
    )
    assert out.refused.draft["claims"][0] == wrong["claims"][0]


async def test_mismatch_makes_no_next_send_no_draft_and_no_retry() -> None:
    other = {**fixtures.chat_body(), "model": "another-model"}
    other["choices"][0]["message"] = calls(tool_call())["choices"][0]["message"]
    r = await rig(other, answer(GOOD))
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_mismatch")
    assert out.stop_confirmed is True and out.candidate is None
    assert len(r.sent(CHAT_PATH)) == 1  # no call 2, no retry
    assert [d["state"] for d in r.reservations() if d["operation"] == "chat"] == ["UNKNOWN"]
    [month] = [d for k, d in r.world.docs().items() if k.startswith("month:")]
    assert month["enabled"] is False


async def test_each_screening_send_is_counted_once_against_the_run_budget() -> None:
    r = await rig(answer(GOOD), answer(GOOD))
    admission = ScreeningAdmission()
    plan = screening_plan("", [NAME])
    # The whole turn is admitted before its first send, then each dispatched call counts once.
    _closed(await r.run(DIRECT, admission=admission), DRAFTED, None)
    shield, pii = len(r.sent(SHIELD_PATH)), len(r.sent(PII_PATH))
    assert (shield, pii) == (plan.shield_calls, len(plan.pii_calls))
    assert admission.totals[:3] == (plan.shield_calls, plan.safety_records, plan.language_records)
    screened = [d for d in r.reservations() if d["operation"] in ("shield", "pii")]
    assert len(screened) == shield + pii and {d["state"] for d in screened} == {"SETTLED"}
    # The same text sent again counts again.
    _closed(await r.run(DIRECT, admission=admission), DRAFTED, None)
    assert admission.totals[0] == 2 * plan.shield_calls
    assert len(r.sent(SHIELD_PATH)) == 2 * shield
    # A turn that would cross a bound sends nothing; its reads alone add nothing.
    assert admission.admit(screening_plan("", ["x"]))  # the run's last Shield call
    before = len(r.reservations())
    full = await rig(answer(GOOD))
    _closed(await full.run(DIRECT, admission=admission), INCOMPLETE, "untrusted_limit")
    _closed(await r.run(DIRECT, admission=admission), INCOMPLETE, "untrusted_limit")
    assert len(r.reservations()) == before and full.requests == []
    assert admission.totals[0] == 2 * plan.shield_calls + 1
    # A send refused at its boundary adds nothing either: the hold stays unsent.
    late = await rig(answer(GOOD), reads=RevokeAt(at=2))  # the Shield call's send boundary
    _closed(await late.run(DIRECT), InvestigationState.FAILED, "actor_revoked")
    assert late.requests == []
    assert [d["state"] for d in late.reservations()] == ["RESERVED"]  # released by the close


async def test_a5_lookup_call_manifest_and_draft_correlate_within_the_run() -> None:
    r = await rig(calls(tool_call()), answer(GOOD))
    out = await r.run(A5)
    _closed(out, DRAFTED, None)
    assert out.manifest is not None and out.candidate is not None
    looked_up = out.lookup
    assert looked_up is not None and looked_up.source_binding["payment_id"] == P_B
    # The same row, read again, hashes to the same evidence ID: p2 still names it.
    p2 = {e.evidence_id for e in out.manifest.entries if e.ref == "p2"}
    assert p2 == {looked_up.evidence_id}
    registered = {g.evidence_id: g for g in out.candidate.registrations}
    assert registered[looked_up.evidence_id].request_nos == (2, 4)  # case_members, then lookup
    assert out.candidate.manifest["request_no"] == 2
    # The server always states what the published records never hold.
    assert out.candidate.draft == {**GOOD, "limitations": ["no_invoice_data", "no_remittance_data"]}


async def test_a5_skipping_the_lookup_fails_even_when_the_member_is_already_registered() -> None:
    reads = MemoryReads()
    # P-b is registered by the pack, so a direct draft would cite it validly.
    r = await rig(answer(GOOD), reads=reads)
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_malformed")
    assert out.lookup is None and out.candidate is None
    assert [t for t, _ in reads.reads if t == "member_detail"] == []


async def test_substituted_text_is_screened_again_and_stays_with_its_request_and_row() -> None:
    # The lookup reads p2 again with another supplier name: request 2 has a new text tuple.
    replaced = member_row(P_B, 342, payment_date=date(2026, 11, 10), supplier_name="Orrin Vale Ltd")
    reads = MemoryReads().with_rows("member_detail", [replaced])
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    assert (len(r.sent(SHIELD_PATH)), len(r.sent(PII_PATH))) == (2, 2)  # never the old result
    assert out.manifest is not None and out.manifest.request_no == 2 and out.lookup is not None
    texts = {e.ref: e for e in out.manifest.entries if e.path == "text"}
    assert (texts["t1"].displayed, texts["t2"].displayed) == (NAME, "Orrin Vale Ltd")
    assert texts["t2"].evidence_id == out.lookup.evidence_id  # bound to the row that held it
    first, second = (json.dumps(body["messages"]) for body in r.sent(CHAT_PATH))
    assert "Orrin Vale Ltd" not in first and "Orrin Vale Ltd" in second


async def test_the_draft_request_offers_only_the_cases_true_claims() -> None:
    # The worked example's pair has one gross: same_gross holds, different_gross doesn't.
    r = await rig(answer(GOOD))
    await r.run(DIRECT)
    [body] = r.sent(CHAT_PATH)
    offered = body["response_format"]["json_schema"]["schema"]["properties"]["claims"]
    predicates = {v["properties"]["predicate"]["enum"][0] for v in offered["items"]["anyOf"]}
    assert "same_gross" in predicates and "different_gross" not in predicates


async def test_every_chat_call_asks_for_no_reasoning() -> None:
    # With reasoning on, a live draft spent its whole output cap reasoning and was cut off.
    a5 = await rig(calls(tool_call()), answer(GOOD))
    _closed(await a5.run(A5), DRAFTED, None)
    direct = await rig(answer(GOOD))
    _closed(await direct.run(DIRECT), DRAFTED, None)
    bodies = [*a5.sent(CHAT_PATH), *direct.sent(CHAT_PATH)]
    assert [b["reasoning_effort"] for b in bodies] == ["none", "none", "none"]
    assert [b["max_completion_tokens"] for b in bodies] == [1_000, 1_000, 1_000]


def _truncated() -> dict[str, Any]:
    usage = {"prompt_tokens": 872, "completion_tokens": 1_000, "total_tokens": 1_872}
    return fixtures.chat_body(content="", finish="length", usage=usage)


async def test_a_truncated_a5_draft_still_shows_which_payment_was_looked_up() -> None:
    from spa.live import _binds_lookup, lookup_member

    r = await rig(calls(tool_call()), _truncated())
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_malformed")
    assert out.candidate is None and out.manifest is not None and out.manifest.request_no == 2
    assert lookup_member(out) == "flag_later" and _binds_lookup(out)


async def test_a_truncated_direct_draft_keeps_the_request_it_was_sent() -> None:
    r = await rig(_truncated())
    out = await r.run(DIRECT)
    _closed(out, INCOMPLETE, "model_malformed")
    assert out.manifest is not None and out.manifest.request_no == 1 and out.lookup is None


# What strict mode documents: https://learn.microsoft.com/azure/ai-foundry/openai/how-to/structured-outputs
_KEYWORDS = {"type", "enum", "anyOf", "properties", "required", "additionalProperties", "items"}


def _keywords(schema: dict[str, Any]) -> set[str]:
    """Every keyword the schema uses; property names aren't keywords."""
    inner = [*schema.get("anyOf", []), *schema.get("properties", {}).values()]
    inner += [schema["items"]] if "items" in schema else []
    return set(schema).union(*(_keywords(s) for s in inner))


async def test_the_sent_schemas_use_only_keywords_azures_strict_mode_supports() -> None:
    a5 = await rig(calls(tool_call()), answer(GOOD))
    _closed(await a5.run(A5), DRAFTED, None)
    direct = await rig(answer(GOOD))
    _closed(await direct.run(DIRECT), DRAFTED, None)
    lookup, draft = a5.sent(CHAT_PATH)
    [smoke] = direct.sent(CHAT_PATH)
    for body in (draft, smoke):
        sent = body["response_format"]["json_schema"]
        assert sent["strict"] is True and _keywords(sent["schema"]) <= _KEYWORDS
    for tool in lookup["tools"]:
        assert _keywords(tool["function"]["parameters"]) <= _KEYWORDS
