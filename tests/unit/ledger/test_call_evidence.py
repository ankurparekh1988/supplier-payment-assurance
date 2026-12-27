"""Each traced model call matches exactly one reservation by its masked reference.

The ledger keeps no call ordinal and often no provider request id, so neither row order
nor request ids can tie a call to its request number: only the masked reference can.
"""

import random
from typing import Any
from uuid import UUID

from spa.app.ai import call_ref, run_ref
from spa.app.call_evidence import CallMatch, TracedCall, TracedRun, match_calls, traced

RUN = UUID("66666666-6666-4666-8666-666666666666")


def _res(res_id: str, state: str = "SETTLED", run: UUID = RUN, **changes: Any) -> dict[str, Any]:
    doc = {
        "id": res_id, "run_id": str(run), "state": state, "operation": "chat",
        "request_id": None, "actual_cost": 120, "prompt_tokens": 900, "completion_tokens": 30,
    }  # fmt: skip
    return {**doc, **changes}


def _line(*calls: str) -> str:
    return (f"agent.run_summary run_ref={run_ref(RUN)} prompt=dup-investigate-a5/3 "
            f"outcome=DRAFTED code=none failures=none lookup=released lookup_member=flag_later "
            f"registered=committed request2_binds_lookup=true calls={','.join(calls)}")  # fmt: skip


def test_calls_match_with_reordered_rows_and_no_request_ids() -> None:
    rows = [_res("r-shield", operation="shield", actual_cost=0), _res("r-one"), _res("r-two")]
    random.Random(4).shuffle(rows)  # noqa: S311 - test order only
    run = traced(_line(f"s:shield:{call_ref('r-shield')}", f"1:chat:{call_ref('r-one')}",
                       f"2:chat:{call_ref('r-two')}"))  # fmt: skip
    calls = run.calls
    assert [(c.request_no, c.operation) for c in calls] == [
        (None, "shield"),
        (1, "chat"),
        (2, "chat"),
    ]
    matches = match_calls(rows, run)
    assert all(m.status == "matched" for m in matches)
    by_ref = {m.call_ref: m for m in matches}
    assert by_ref[call_ref("r-one")] == CallMatch(
        call_ref("r-one"), "matched", "SETTLED", 120, 900, 30
    )
    assert len(matches) == 3


def test_unknown_reservations_are_matched_and_reported_unknown() -> None:
    rows = [_res("r-one", state="UNKNOWN", actual_cost=None, prompt_tokens=None,
                 completion_tokens=None)]  # fmt: skip
    [match] = match_calls(rows, traced(_line(f"1:chat:{call_ref('r-one')}")))
    assert (match.status, match.state, match.actual_cost) == ("matched", "UNKNOWN", None)


def test_missing_or_ambiguous_matches_are_unverified() -> None:
    other = UUID(int=5)
    rows = [_res("r-one"), _res("r-extra"), _res("r-foreign", run=other)]
    calls = [
        TracedCall(run_ref(RUN), 1, "chat", call_ref("r-one")),
        TracedCall(run_ref(RUN), 2, "chat", call_ref("r-absent")),  # no reservation
        TracedCall(run_ref(RUN), 3, "chat", call_ref("r-foreign")),  # another run's row
    ]
    matches = {m.call_ref: m for m in match_calls(rows, TracedRun(run_ref(RUN), calls))}
    assert matches[call_ref("r-one")].status == "matched"
    assert matches[call_ref("r-absent")].status == "unverified"
    assert matches[call_ref("r-foreign")].status == "unverified"
    # A reservation of the run that no trace names is reported, never silently dropped.
    assert matches[call_ref("r-extra")].status == "unverified"
    duplicated = match_calls([_res("r-one"), _res("r-one")], TracedRun(run_ref(RUN), calls[:1]))
    assert [m.status for m in duplicated] == ["unverified"]


def test_a_summary_without_calls_still_reports_its_runs_reservations() -> None:
    # A reserve that committed but whose acknowledgement was lost leaves no trace.
    run = traced(_line("none"))
    assert (run.run_ref, run.calls) == (run_ref(RUN), [])
    [match] = match_calls([_res("r-lost", state="RELEASED")], run)
    assert (match.call_ref, match.status) == (call_ref("r-lost"), "unverified")


def test_one_reference_traced_twice_matches_nothing() -> None:
    one = call_ref("r-one")
    run = TracedRun(run_ref(RUN), [TracedCall(run_ref(RUN), 1, "chat", one),
                                   TracedCall(run_ref(RUN), 2, "chat", one)])  # fmt: skip
    matches = match_calls([_res("r-one")], run)
    assert [(m.call_ref, m.status) for m in matches] == [(one, "unverified"), (one, "unverified")]
    assert all(m.actual_cost is None for m in matches)  # one liability is never counted twice


def test_an_operation_that_differs_from_the_reservation_matches_nothing() -> None:
    one = call_ref("r-one")
    run = TracedRun(run_ref(RUN), [TracedCall(run_ref(RUN), None, "shield", one)])
    [match] = match_calls([_res("r-one", operation="chat")], run)
    assert (match.call_ref, match.status, match.state) == (one, "unverified", None)
