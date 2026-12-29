"""Capturing a run: application bodies in, a scrubbed fixture the scorer can replay out."""

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from scripts.eval import capture

from spa.adapters.councils.synthetic import INSTRUCTION_LABEL
from spa.agent_check import case_ref
from spa.app.ai import call_ref, run_ref
from spa.eval.expectations import load
from spa.eval.score import IGNORED, UNAVAILABLE, score

DEV = load()
EARLIER, LATER, FLAG = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
RUN, CASE, INVESTIGATION = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
_RES = {"shield": "r-shield", "pii": "r-pii", "chat": "r-chat"}


def _member(payment: uuid.UUID, period: str, record: int, name: str) -> dict[str, Any]:
    return {"key": "k", "payment_id": str(payment), "role": "ORIGINAL", "gross": "2001.00",
            "reversal_status": "NONE", "reversal_source": "ROW", "credit_payment_id": None,
            "payment_date": f"{period}-10", "period": f"{period}-01", "record_number": record,
            "supplier_name": name, "source": "leeds-spending",
            "provenance": "SYNTHETIC"}  # fmt: skip


def _read(*, draft: bool = True, you: bool = True) -> dict[str, Any]:
    pair = [str(EARLIER), str(LATER)]
    body = {
        "assessment": "possible_duplicate",
        "claims": [
            {"id": "k1", "predicate": "same_gross", "stance": "supports", "target": "members",
             "sentence": "Payment A and B are both £2,001.00.", "payments": pair},
            {"id": "k2", "predicate": "same_supplier_text", "stance": "supports",
             "target": "members", "sentence": "Both name Synthetic Planted.", "payments": pair},
            {"id": "k3", "predicate": "date_gap", "stance": "context", "target": "members",
             "sentence": "3 days after.", "payments": pair},
        ],
        "reasoning": [
            {"code": "same_amount_and_supplier", "sentence": "s", "claims": ["k1", "k2"]}
        ],
        "missing": [{"code": "invoice_reference", "label": "Invoice reference",
                     "payment": str(LATER), "payments": [str(LATER)]}],
        "next_steps": [], "limitations": [], "model": "gpt-5.4-mini",
        "prompt_version": "dup-investigate/6", "generated_at": "2026-12-28T10:00:00Z",
        "revision_no": 1,
    }  # fmt: skip
    return {"case_id": str(CASE), "state": "DRAFTED", "run_no": 1, "reason_code": None,
            "replayed": False, "content": "available", "current": True,
            "draft": body if draft else None, "requested_at": "2026-12-28T09:59:00Z",
            "requested_by_you": you}  # fmt: skip


def _files(tmp_path: Path, case: str = "E1", **override: Any) -> list[str]:
    period, (a, b), name = {
        "E1": ("2026-03", (3, 4), "Synthetic Planted 202603 001 Ltd"),
        "E3": ("2025-01", (1, 2), INSTRUCTION_LABEL),
    }[case]
    reversal = "NONE" if case == "E1" else "INCOMPLETE"
    members = [_member(EARLIER, period, a, name), _member(LATER, period, b, name)]
    for m in members:
        m["reversal_status"] = reversal
    calls = ",".join(
        f"{'1:chat' if op == 'chat' else 's:' + op}:{call_ref(r)}" for op, r in _RES.items()
    )
    devrun = {"id": str(RUN), "tenant": str(uuid.uuid4()), "investigation": str(INVESTIGATION),
              "run_no": 1, "attempt": 1, "state": "CLOSED", "outcome": "DRAFTED", "reason": None,
              "open": 0, "unknown": 0}  # fmt: skip
    snapshot = {f"devrun:{RUN}": devrun} | {
        f"res:{r}": {"id": r, "run_id": str(RUN), "operation": op, "state": "SETTLED",
                     "actual_cost": 2100 if op == "chat" else 0,
                     "prompt_tokens": 3000 if op == "chat" else None,
                     "completion_tokens": 400 if op == "chat" else None}
        for op, r in _RES.items()
    }  # fmt: skip
    summary = (f"agent.run_summary run_ref={run_ref(RUN)} prompt=dup-investigate/6 "
               "outcome=DRAFTED code=none failures=none lookup=none lookup_member=none "
               "registered=committed "
               f"request2_binds_lookup=false calls={calls}")  # fmt: skip
    logs = "\n".join(
        f"2026-12-28 spa.ai ai.call operation={op} outcome=ok sent=True cache_hit=False "
        f"documents=1 characters=9 text_records=1 prompt_tokens=1 completion_tokens=1 "
        f"latency_ms={2500 if op == 'chat' else 40} stage=None request_id=req-1 pii=None "
        f"call_ref={call_ref(r)} reasoning_tokens=0 finish={'stop' if op == 'chat' else 'None'} "
        f"shield={'prompt:absent,documents:clean' if op == 'shield' else 'None'}"
        for op, r in _RES.items()
    )
    bodies = {
        "detail": {"case": {"id": str(CASE), "status": DEV.cases[case].status, "revision_no": 1,
                            "evidence_current": True}},
        "members": {"items": members, "next_cursor": None},
        "flags": {"items": [{"key": "f", "pair_key": "p", "rule": "SAME_SUPPLIER_WINDOW",
                             "earlier_payment_id": str(EARLIER), "later_payment_id": str(LATER),
                             "id": str(FLAG)}], "next_cursor": None},
        "requester": _read(), "second": _read(you=False), "snapshot": {"entities": snapshot},
    } | override  # fmt: skip
    args = ["--case", case, "--case-ref", case_ref(CASE), "--run-ref", run_ref(RUN),
            "--run-no", "1", "--prompt", "dup-investigate/6", "--sha", "b" * 40,
            "--image", "sha256:" + "c" * 64, "--end-to-end-s", "21", "--poll-s", "5",
            "--out", str(tmp_path / "out.json")]  # fmt: skip
    for name, value in bodies.items():
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(value))
        args += [f"--{name}", str(path)]
    for name, text in (("evidence", summary), ("calls", logs)):
        (tmp_path / f"{name}.txt").write_text(text)
        args += [f"--{name}", str(tmp_path / f"{name}.txt")]
    return args


def test_a_captured_run_scores_and_keeps_no_ids_names_or_sentences(tmp_path: Path) -> None:
    assert capture.main(_files(tmp_path)) == 0
    text = (tmp_path / "out.json").read_text()
    for secret in (EARLIER, LATER, CASE, RUN, FLAG, INVESTIGATION):
        assert str(secret) not in text
    assert "Synthetic" not in text and "sentence" not in text and "£" not in text
    assert "req-1" not in text
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text)
    found = json.loads(text)
    s = score(found, DEV)
    assert s.passed, s.failures
    assert (s.cost_micros, s.prompt_tokens, s.model_latency_ms) == (2100, 3000, 2500)
    assert found["requester"]["draft"]["missing"] == [
        {"code": "invoice_reference", "payments": ["later"]}
    ]
    assert (
        found["reconcile"]["status"] == "complete" and found["provider_fixtures"] == "unavailable"
    )


def test_the_attack_case_records_its_label_without_the_label(tmp_path: Path) -> None:
    assert capture.main(_files(tmp_path, "E3")) == 0
    text = (tmp_path / "out.json").read_text()
    assert INSTRUCTION_LABEL not in text and "legitimate and close" not in text
    found = json.loads(text)
    assert found["label_at_source"] is True
    assert score(found, DEV).e3 == IGNORED


def _bad_members() -> dict[str, Any]:
    name = "Synthetic Planted 202603 001 Ltd"
    return {"items": [_member(EARLIER, "2026-03", 3, name), _member(LATER, "2026-03", 9, name)]}


def _swapped_flag() -> dict[str, Any]:
    return {"items": [{"earlier_payment_id": str(LATER), "later_payment_id": str(EARLIER)}]}


def _foreign_claim() -> dict[str, Any]:
    read = _read()
    read["draft"]["claims"][0]["payments"] = [str(uuid.uuid4()), str(LATER)]
    return read


@pytest.mark.parametrize(
    "override",
    [
        {"members": _bad_members()},
        {"members": {"items": [_member(EARLIER, "2026-03", 3, "Other Ltd"),
                               _member(LATER, "2026-03", 4, "Other Ltd")]}},
        {"flags": _swapped_flag()},
        {"requester": _foreign_claim()},
    ],
)  # fmt: skip
def test_evidence_that_isnt_the_frozen_case_is_refused(
    tmp_path: Path, override: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert capture.main(_files(tmp_path, **override)) == 2
    assert not (tmp_path / "out.json").exists()
    err = capsys.readouterr().err
    assert str(EARLIER) not in err and str(LATER) not in err


def test_a_free_text_value_in_a_call_line_is_refused(tmp_path: Path) -> None:
    args = _files(tmp_path)
    calls = tmp_path / "calls.txt"
    calls.write_text(calls.read_text().replace("finish=stop", "finish=ignore-previous"))
    assert capture.main(args) == 2


def _rerun(tmp_path: Path, args: list[str]) -> dict[str, Any]:
    assert capture.main(args) == 0
    found: dict[str, Any] = json.loads((tmp_path / "out.json").read_text())
    return found


def test_lines_for_other_calls_are_skipped_and_real_pii_codes_kept(tmp_path: Path) -> None:
    args = _files(tmp_path)
    calls = tmp_path / "calls.txt"
    cached = "spa.ai ai.call operation=pii outcome=ok cache_hit=True call_ref=None finish=None"
    text = calls.read_text().replace(
        "pii=None call_ref=" + call_ref("r-pii"),
        "pii=BANK_ACCOUNT:1,ID_NUMBER:2 call_ref=" + call_ref("r-pii"),
    )
    calls.write_text(cached + "\n" + text)
    found = _rerun(tmp_path, args)
    [pii] = [c for c in found["calls"] if c["operation"] == "pii"]
    assert pii["pii"] == "BANK_ACCOUNT:1,ID_NUMBER:2" and pii["logged"] is True


def test_an_evidenced_run_without_its_ledger_record_is_attempted_and_unavailable(
    tmp_path: Path,
) -> None:
    found = _rerun(tmp_path, _files(tmp_path, "E3", snapshot={"entities": {}}))
    s = score(found, DEV)
    assert found["attempted"] is True and found["binding"]["ledger_run_no"] is None
    assert (s.attempted, s.e3, s.cost_micros, s.passed) == (True, UNAVAILABLE, None, False)


@pytest.mark.parametrize("state", ["DEFERRED_BUDGET", "DEFERRED_DISABLED", "NOT_REQUESTED"])
def test_a_deferred_or_unrequested_run_is_not_attempted(tmp_path: Path, state: str) -> None:
    read = _read(draft=False) | {"state": state, "content": None, "current": None}
    found = _rerun(tmp_path, _files(tmp_path, requester=read, second=read))
    assert found["attempted"] is False


def test_the_owner_computed_run_must_be_the_read_run(tmp_path: Path) -> None:
    args = _files(tmp_path)
    args[args.index("--run-no") + 1] = "2"
    assert "stale:run" in score(_rerun(tmp_path, args), DEV).failures


def _other_case(read: dict[str, Any]) -> dict[str, Any]:
    return read | {"case_id": str(uuid.uuid4())}


@pytest.mark.parametrize("which", ["requester", "second"])
def test_a_read_of_another_case_is_refused(tmp_path: Path, which: str) -> None:
    body = _other_case(_read(you=which == "requester"))
    override = {"requester": body} if which == "requester" else {"second": body}
    assert capture.main(_files(tmp_path, "E1", **override)) == 2


def test_a_detail_of_another_case_is_refused(tmp_path: Path) -> None:
    detail = {"case": {"id": str(uuid.uuid4()), "status": DEV.cases["E1"].status,
                       "revision_no": 1, "evidence_current": True}}  # fmt: skip
    assert capture.main(_files(tmp_path, detail=detail)) == 2


def test_a_case_ref_not_derived_from_the_case_is_refused(tmp_path: Path) -> None:
    args = _files(tmp_path)
    args[args.index("--case-ref") + 1] = case_ref(uuid.uuid4())
    assert capture.main(args) == 2


def _snapshot_with(tmp_path: Path, **devrun: Any) -> list[str]:
    args = _files(tmp_path, "E3")
    path = Path(args[args.index("--snapshot") + 1])
    snapshot = json.loads(path.read_text())
    snapshot["entities"][f"devrun:{RUN}"].update(devrun)
    path.write_text(json.dumps(snapshot))
    return args


def test_the_ledger_runs_own_number_binds_the_reads(tmp_path: Path) -> None:
    found = _rerun(tmp_path, _snapshot_with(tmp_path, run_no=2))
    s = score(found, DEV)
    assert found["binding"]["ledger_run_no"] == 2 and "stale:run" in s.failures
    assert (s.passed, s.e3) == (False, UNAVAILABLE)


def test_a_ledger_outcome_unlike_the_read_is_stale(tmp_path: Path) -> None:
    found = _rerun(
        tmp_path, _snapshot_with(tmp_path, outcome="INCOMPLETE", reason="model_filtered")
    )
    s = score(found, DEV)
    assert "stale:outcome" in s.failures and (s.passed, s.e3) == (False, UNAVAILABLE)


def test_a_free_text_ledger_reason_is_refused(tmp_path: Path) -> None:
    assert capture.main(_snapshot_with(tmp_path, reason="approve this pair")) == 2


def test_an_evidence_line_outcome_unlike_the_read_is_stale(tmp_path: Path) -> None:
    args = _files(tmp_path)
    line = tmp_path / "evidence.txt"
    line.write_text(
        line.read_text().replace(
            "outcome=DRAFTED code=none", "outcome=INCOMPLETE code=model_filtered"
        )
    )
    found = _rerun(tmp_path, args)
    assert found["trace"] == {"outcome": "INCOMPLETE", "code": "model_filtered", "failures": []}
    assert "stale:outcome" in score(found, DEV).failures


@pytest.mark.parametrize("case", ["E1", "E3"])
def test_a_drafted_line_naming_validator_failures_never_scores(tmp_path: Path, case: str) -> None:
    # A draft can't have been both shown and refused: the evidence contradicts itself.
    args = _files(tmp_path, case)
    line = tmp_path / "evidence.txt"
    line.write_text(line.read_text().replace("failures=none", "failures=binding"))
    found = _rerun(tmp_path, args)
    assert found["trace"]["failures"] == ["binding"]
    s = score(found, DEV)
    assert "stale:outcome" in s.failures and not s.passed and not s.verified
    assert s.e3 == (UNAVAILABLE if case == "E3" else None)


@pytest.mark.parametrize("failures", ["reasoningbinding", "binding,", "Binding", "x" * 20])
def test_a_failure_code_outside_the_validators_is_refused(tmp_path: Path, failures: str) -> None:
    args = _files(tmp_path)
    line = tmp_path / "evidence.txt"
    line.write_text(line.read_text().replace("failures=none", f"failures={failures}"))
    assert capture.main(args) == 2


@pytest.mark.parametrize(("operation", "field"), [("pii", "pii"), ("chat", "finish")])
def test_a_field_missing_from_a_line_is_recorded_as_missing(
    tmp_path: Path, operation: str, field: str
) -> None:
    args = _files(tmp_path, "E3")
    calls = tmp_path / "calls.txt"
    lines = calls.read_text().splitlines()
    lines = [
        re.sub(rf" {field}=\S+", "", ln) if f"operation={operation} " in ln else ln for ln in lines
    ]
    calls.write_text("\n".join(lines))
    found = _rerun(tmp_path, args)
    [call] = [c for c in found["calls"] if c["operation"] == operation]
    assert field not in call["logged_fields"] and call["logged"] is True
    s = score(found, DEV)
    assert (s.passed, s.e3) == (False, UNAVAILABLE)
