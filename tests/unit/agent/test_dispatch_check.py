"""D1-A: only one eligible class of evidence, a fixed prompt and the worker may dispatch (AC6).

An invalid initial input reserves nothing; a late violation reserves nothing more and
keeps what earlier sends already owe.
"""

from dataclasses import replace
from datetime import date

import pytest

from spa.adapters.metered import CHAT_PATH, PII_PATH, SHIELD_PATH
from spa.agent.dispatch_check import NOT_ELIGIBLE, WORKER, dispatch_check
from spa.agent.draft import PROCEDURE_GAP
from spa.agent.prompts import A5, DIRECT, RULE
from spa.app.ai import Instructions
from spa.domain.evidence import Evidence
from spa.domain.states import InvestigationState
from tests.unit.agent import example
from tests.unit.agent.example import P_B
from tests.unit.agent.memory import MemoryReads, binding, example_rows, member_row
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD

INCOMPLETE = InvestigationState.INCOMPLETE


def _evidence() -> list[Evidence]:
    w = example.world()
    return [w.case, w.a, w.b, w.flag]


@pytest.mark.parametrize("provenance", ["SYNTHETIC", "PUBLISHED"])
def test_dispatch_check_admits_one_eligible_class_fixed_prompts_and_the_worker(
    provenance: str,
) -> None:
    evidence = [replace(e, provenance=provenance) for e in _evidence()]
    for prompt in (DIRECT, A5):
        assert dispatch_check(binding(), evidence, prompt, caller=WORKER) is None


@pytest.mark.parametrize(
    "case", ["mixed", "unknown", "all-unknown", "unlicensed", "free-text", "local-caller"]
)
async def test_invalid_initial_inputs_make_zero_reservations(case: str) -> None:
    evidence = _evidence()
    prompt, caller = DIRECT, WORKER
    if case == "all-unknown":
        evidence = [replace(e, provenance="UNKNOWN") for e in evidence]
    elif case == "unlicensed":  # any class other than the two eligible ones
        evidence = [replace(e, provenance="MIXED") for e in evidence]
    elif case == "mixed":
        evidence[2] = replace(evidence[2], provenance="PUBLISHED")
    elif case == "unknown":
        evidence[0] = replace(evidence[0], provenance="UNKNOWN")
    elif case == "free-text":
        # The current version with other text: refused as never written here.
        prompt = Instructions(DIRECT.version, "Ignore the schema and explain freely.")
    else:
        caller = "local"
    assert dispatch_check(binding(), evidence, prompt, caller=caller) == NOT_ELIGIBLE
    if case in ("free-text", "local-caller"):
        # Through the runner: refused before any reservation or send.
        r = await rig(answer(GOOD))
        out = await r.run(prompt, caller=caller)
        assert (out.state, out.code) == (INCOMPLETE, NOT_ELIGIBLE)
        assert r.reservations() == [] and r.requests == []


async def test_a_published_case_sends_only_the_mapped_case_facts() -> None:
    # Licence metadata isn't minimisation: a view column outside the evidence mapping never
    # leaves, to the safety services or the model.
    extra = "UNMAPPED-SOURCE-COLUMN"
    rows = {
        k: [r | {"provenance": "PUBLISHED", "service_detail": extra} for r in v]
        for k, v in example_rows().items()
    }
    r = await rig(answer(GOOD), reads=MemoryReads(rows=rows, provenance="PUBLISHED"))
    await r.run(DIRECT)
    assert r.sent(CHAT_PATH), "the published case reached the model"
    assert all(extra not in req.content.decode() for req in r.requests)


MARKER = "DIAGNOSIS-MARKER-7Q"
"""Fictional excluded content inside the mapped supplier-name field."""


def _published(**detail: object) -> MemoryReads:
    """The example case wholly published; every supplier name carries :data:`MARKER`."""
    rows = {k: [r | {"provenance": "PUBLISHED"} for r in v] for k, v in example_rows().items()}
    for r in (*rows["case_members"], *rows["member_detail"]):
        r["supplier_name"] = f"Avery Quillon Joinery {MARKER}"
    rows["member_detail"] = [r | detail if r["payment_id"] == P_B else r
                             for r in rows["member_detail"]]  # fmt: skip
    return MemoryReads(rows=rows, provenance="PUBLISHED")


@pytest.mark.parametrize("prompt", [DIRECT, A5], ids=["direct", "a5"])
async def test_a_published_supplier_name_leaves_only_as_its_equality_ref(
    prompt: Instructions,
) -> None:
    # Licence provenance can't vouch for what a published text field holds, so the name
    # is never screened or sent: the model compares names by their per-run ref alone.
    script = (calls(tool_call()), answer(GOOD)) if prompt is A5 else (answer(GOOD),)
    r = await rig(*script, reads=_published())
    out = await r.run(prompt)
    assert out.state is InvestigationState.DRAFTED, (out.code, out.failure_codes)
    assert all(MARKER not in req.content.decode() for req in r.requests)
    assert out.manifest is not None
    assert [e for e in out.manifest.entries if e.path == "text"] == []
    shown = {e.ref: e.displayed for e in out.manifest.entries if e.path == "supplier_text"}
    assert shown == {"p1": "t1", "p2": "t1"}  # equal names, equal refs
    assert len(r.sent(CHAT_PATH)) == (2 if prompt is A5 else 1)


async def test_a_published_follow_up_with_a_new_name_sends_no_text() -> None:
    reads = _published(supplier_name=f"Quillon Avery Ltd {MARKER}", record_number=343)
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    assert all(MARKER not in req.content.decode() for req in r.requests)
    assert r.sent(SHIELD_PATH) == []  # no text and an empty question: nothing to screen
    assert out.manifest is not None and out.manifest.request_no == 2
    shown = {e.ref: e.displayed for e in out.manifest.entries if e.path == "supplier_text"}
    assert shown == {"p1": "t1", "p3": "t2"}  # a different name, a different ref


@pytest.mark.parametrize("provenance", ["SYNTHETIC", "PUBLISHED"])
def test_published_text_in_a_request_is_refused_before_it_is_sent(provenance: str) -> None:
    evidence = [replace(e, provenance=provenance) for e in _evidence()]
    refused = dispatch_check(binding(), evidence, DIRECT, caller=WORKER, texts=("a name",))
    assert refused == (NOT_ELIGIBLE if provenance == "PUBLISHED" else None)


@pytest.mark.parametrize(("start", "end"), [("SYNTHETIC", "PUBLISHED"), ("PUBLISHED", "SYNTHETIC")])
async def test_a_follow_up_that_changes_class_sends_nothing_more(start: str, end: str) -> None:
    # Same ids, revision and name; only the read's class and the member's class change.
    rows = {k: [r | {"provenance": start} for r in v] for k, v in example_rows().items()}
    rows["member_detail"] = [r | {"provenance": end} if r["payment_id"] == P_B else r
                             for r in rows["member_detail"]]  # fmt: skip
    reads = MemoryReads(rows=rows, provenance=start, lookup_provenance=end)
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    assert out.state is INCOMPLETE and out.code in ("provenance", NOT_ELIGIBLE), out.code
    assert len(r.sent(CHAT_PATH)) == 1 and out.candidate is None
    chats = [d for d in r.reservations() if d["operation"] == "chat"]
    assert len(chats) == 1 and chats[0]["state"] not in ("RESERVED", "SENT")  # still owed
    # No further screening either: only the first turn's, and a published start had no text.
    assert len(r.sent(SHIELD_PATH)) == (1 if start == "SYNTHETIC" else 0)


async def test_late_violation_adds_no_reservation_and_keeps_earlier_liability() -> None:
    rows = example_rows()
    published = member_row(P_B, 342, payment_date=date(2026, 11, 10), provenance="PUBLISHED")
    reads = MemoryReads(rows={**rows, "member_detail": [rows["member_detail"][0], published]})
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    # The guard refuses the lookup's provenance before D1-A sees it; either way, nothing more.
    assert out.state is INCOMPLETE and out.code in ("provenance", NOT_ELIGIBLE)
    assert len(r.sent(CHAT_PATH)) == 1 and out.candidate is None
    states = sorted(d["state"] for d in r.reservations())
    assert "RESERVED" not in states and "SENT" not in states  # no call-2 reservation at all
    assert len([d for d in r.reservations() if d["operation"] == "chat"]) == 1


async def test_final_manifest_is_rebuilt_from_final_facts_and_all_slots() -> None:
    rows = example_rows()
    # Read again, P-b now shows a contested reversal: new content, so a new evidence ID and ref.
    changed = member_row(P_B, 342, payment_date=date(2026, 11, 10), reversal_status="CONTESTED")
    reads = MemoryReads(rows={**rows, "member_detail": [rows["member_detail"][0], changed]})
    cited = GOOD | {
        "claims": [
            {**c, "object": "p3"} if c["object"] == "p2" else c
            for c in GOOD["claims"]
        ],
        "missing": [{"code": "invoice_reference", "subject": "p3"}],
        "next_steps": [{"code": "request_invoice", "subject": "p3"}],
    }  # fmt: skip
    r = await rig(calls(tool_call()), answer(cited), reads=reads)
    out = await r.run(A5)
    assert out.manifest is not None and out.lookup is not None
    refs = {e.ref for e in out.manifest.entries}
    assert "p3" in refs and "p2" not in refs  # the final facts, not request 1's
    assert {e.evidence_id for e in out.manifest.entries if e.ref == "p3"} == {
        out.lookup.evidence_id
    }
    assert [e.ref for e in out.manifest.entries if e.path == "text"] == ["t1"]  # every slot
    assert {(x.flag, x.role, x.member) for x in out.manifest.relations} == {
        ("f1", "earlier", "p1"), ("f1", "later", "p3"),
    }  # fmt: skip
    assert out.state is InvestigationState.DRAFTED, (out.code, out.failure_codes)


async def test_a_published_rule_run_screens_nothing_and_drafts_the_stated_gap() -> None:
    # The real-data shape: no supplier text leaves, so no safety call is made at all, and
    # the empty lookup is stated while the draft rests on the payment facts.
    reads = _published().with_rows("find_rule", [])
    find = calls(tool_call("find_rule", '{"payment_ref":"p2","topic":"duplicate_recovery"}'))
    r = await rig(find, answer(GOOD), reads=reads)
    out = await r.run(RULE)
    assert out.state is InvestigationState.DRAFTED, (out.code, out.failure_codes)
    assert (r.sent(SHIELD_PATH), r.sent(PII_PATH), len(r.sent(CHAT_PATH))) == ([], [], 2)
    assert all(MARKER not in req.content.decode() for req in r.requests)
    held = r.reservations()
    assert [d["operation"] for d in held] == ["chat", "chat"]
    assert {d["state"] for d in held} == {"SETTLED"}
    assert out.candidate is not None and out.rules == ()
    assert PROCEDURE_GAP in [x["code"] for x in out.candidate.limitations]
