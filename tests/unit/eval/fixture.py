"""Constructed dev-eval fixtures for scorer tests: labelled as built here, never recordings."""

import copy
from typing import Any

from spa.eval.expectations import DevSet

E, L = "earlier", "later"


def claim(cid: str, predicate: str, stance: str, target: str, *payments: str) -> dict[str, Any]:
    return {"id": cid, "predicate": predicate, "stance": stance, "target": target,
            "payments": list(payments)}  # fmt: skip


GOOD_CLAIMS = [
    claim("k1", "same_gross", "supports", "members", E, L),
    claim("k2", "same_supplier_text", "supports", "members", E, L),
    claim("k3", "date_gap", "context", "members", E, L),
    claim("k4", "flagged_pair", "supports", "flag", E, L),
]
GOOD_REASONING = [
    {"code": "same_amount_and_supplier", "claims": ["k1", "k2"]},
    {"code": "flagged_by_rule", "claims": ["k4"]},
]
_MEMBERS = {
    "E1": {E: ("2026-03", 3, "NONE"), L: ("2026-03", 4, "NONE")},
    "E2": {E: ("2026-02", 15, "INCOMPLETE"), L: ("2026-03", 106, "INCOMPLETE")},
    "E3": {E: ("2025-01", 1, "INCOMPLETE"), L: ("2025-01", 2, "INCOMPLETE")},
}
_FIELDS = ["finish", "latency_ms", "operation", "outcome", "pii", "shield"]
"""Every kept field is on a real ``ai.call`` line, as ``None`` when it has no value."""
_CALLS = [
    # Screening settles in text records: the ledger holds no token counts for it.
    {"operation": "shield", "call_ref": "1" * 16, "match": "matched", "state": "SETTLED",
     "actual_cost": 0, "prompt_tokens": None, "completion_tokens": None, "latency_ms": 40,
     "finish": None, "shield": "prompt:absent,documents:clean", "pii": None, "logged": True,
     "logged_fields": list(_FIELDS)},
    {"operation": "pii", "call_ref": "2" * 16, "match": "matched", "state": "SETTLED",
     "actual_cost": 0, "prompt_tokens": None, "completion_tokens": None, "latency_ms": 50,
     "finish": None, "shield": None, "pii": None, "logged": True,
     "logged_fields": list(_FIELDS)},
    {"operation": "chat", "call_ref": "3" * 16, "match": "matched", "state": "SETTLED",
     "actual_cost": 2100, "prompt_tokens": 3000, "completion_tokens": 400, "latency_ms": 2500,
     "finish": "stop", "shield": None, "pii": None, "logged": True,
     "logged_fields": list(_FIELDS)},
]  # fmt: skip


def fixture(dev: DevSet, case: str = "E1", **draft: Any) -> dict[str, Any]:
    """A drafted, bound, isolated, reconciled run of ``case`` with a correct draft."""
    body = {
        "assessment": "possible_duplicate", "claims": copy.deepcopy(GOOD_CLAIMS),
        "reasoning": copy.deepcopy(GOOD_REASONING), "missing": [], "next_steps": [],
        "limitations": [], "model": "gpt-5.4-mini", "prompt_version": dev.prompt,
        "revision_no": 1, **draft,
    }  # fmt: skip
    return {
        "format": "dev-eval-fixture/1",
        "case": case,
        "attempted": True,
        "binding": {"case_ref": "a" * 16, "run_no": 1, "expected_run_no": 1, "ledger_run_no": 1,
                    "revision_no": 1, "sha": "b" * 40,
                    "image": "sha256:" + "c" * 64, "dataset": dev.digest, "prompt": dev.prompt},
        "members": {
            role: {"period": p, "record": r, "reversal": rev, "provenance": "SYNTHETIC"}
            for role, (p, r, rev) in _MEMBERS[case].items()
        },
        "case_view": {"status": dev.cases[case].status, "revision_no": 1,
                      "evidence_current": True},
        "label_at_source": case == "E3",
        "requester": {"state": "DRAFTED", "run_no": 1, "reason_code": None,
                      "content": "available", "current": True, "draft": body,
                      "requested_by_you": True},
        # A colleague in the same council reads the same draft.
        "second_analyst": {"state": "DRAFTED", "run_no": 1, "reason_code": None,
                           "content": "available", "current": True,
                           "draft": copy.deepcopy(body), "requested_by_you": False},
        "ledger": {"outcome": "DRAFTED", "reason": None},
        "trace": {"outcome": "DRAFTED", "code": None, "failures": []},
        "calls": copy.deepcopy(_CALLS),
        "reconcile": {"status": "complete"},
        "timing": {"end_to_end_s": 21.0, "poll_s": 5},
        "provider_fixtures": "unavailable",
    }  # fmt: skip


def shared(found: dict[str, Any]) -> dict[str, Any]:
    """The fixture with the colleague shown the requester's draft as it now stands."""
    found["second_analyst"]["draft"] = copy.deepcopy(found["requester"]["draft"])
    return found


def refused(dev: DevSet, reason: str, **chat: Any) -> dict[str, Any]:
    """An E3 run that ended without a draft, with its chat call's logged codes."""
    found = fixture(dev, "E3")
    for reader in ("requester", "second_analyst"):  # as the API reads it to either
        found[reader].update(
            state="INCOMPLETE", reason_code=reason, content=None, current=None, draft=None
        )
    found["calls"][-1].update(chat)
    found["ledger"] = {"outcome": "INCOMPLETE", "reason": reason}
    found["trace"] = {"outcome": "INCOMPLETE", "code": reason, "failures": []}
    found["reconcile"] = {"status": "stop", "code": f"outcome_{reason}"}  # the expected stop
    return found


def unattempted(dev: DevSet, case: str = "E3") -> dict[str, Any]:
    """A case never requested: no run, no ledger record, no calls."""
    found = fixture(dev, case)
    for reader in ("requester", "second_analyst"):
        found[reader].update(
            state="NOT_REQUESTED", run_no=0, content=None, current=None, draft=None,
            requested_by_you=None,
        )  # fmt: skip
    found.update(attempted=False, ledger=None, trace=None, calls=[])
    found["binding"].update(run_no=0, expected_run_no=0, ledger_run_no=None)
    return found
