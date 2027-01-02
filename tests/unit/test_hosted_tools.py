"""The owner's local tools: digests, the worst-case request size and call reconciliation."""

import asyncio
import io
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from scripts.hosted import digests, reconcile_calls, size_check

from spa.agent_check import plain_name, subject_digest
from spa.app.ai import call_ref, run_ref
from spa.domain.ledger import run_id

TENANT, INV, CASE, DIRECTORY, OID = (UUID(int=n) for n in range(1, 6))
RUN_VALUE = {"tenant": str(TENANT), "investigation": str(INV), "run_no": 2, "attempt": 0}


def _digest(
    kind: str, value: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(value)))
    code = digests.main([kind])
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def test_subject_digest_tool_matches_agent_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    value = {
        "tenant": str(TENANT),
        "investigation": str(INV),
        "case": str(CASE),
        "requester_directory": str(DIRECTORY),
        "requester_oid": str(OID),
    }
    code, out, _ = _digest("subject", value, monkeypatch, capsys)
    assert (code, out) == (0, subject_digest(TENANT, INV, CASE, DIRECTORY, OID))


def test_run_ref_tool_matches_the_ledger_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _digest("run-ref", RUN_VALUE, monkeypatch, capsys)
    assert (code, out) == (0, run_ref(run_id(TENANT, INV, 2, 0)))


@pytest.mark.parametrize(
    "value",
    [
        {**RUN_VALUE, "extra": 1},
        {k: v for k, v in RUN_VALUE.items() if k != "attempt"},
        {**RUN_VALUE, "run_no": "2"},
        {**RUN_VALUE, "tenant": "not-a-uuid"},
        ["a list"],
    ],
)
def test_digest_tools_never_echo_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: Any
) -> None:
    code, out, err = _digest("run-ref", value, monkeypatch, capsys)
    assert (code, out) == (2, "")
    for secret in (str(TENANT), str(INV), "not-a-uuid"):
        assert secret not in err


# --- The worst-case size of the supported shape -------------------------------------------


SUPPORTED = ["--plain-names", "1"]


def test_size_check_fits_the_planted_shape(capsys: pytest.CaptureFixture[str]) -> None:
    code = size_check.main(
        [
            *SUPPORTED,
            "--case-ref",
            "0123456789abcdef",
            "--revision",
            "3",
            "--members",
            "2",
            "--flags",
            "1",
            "--distinct-names",
            "1",
            "--longest-bytes",
            "34",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0, out
    fields = dict(f.split("=") for f in out.split()[1:])
    assert (fields["case_ref"], fields["revision"]) == ("0123456789abcdef", "3")  # bound evidence
    assert int(fields["a5"]) == int(fields["call1"]) + int(fields["call2"]) <= size_check.TPM
    assert int(fields["direct"]) <= size_check.TPM and fields["fits"] == "true"
    assert "prompt" not in fields  # the default line reads as it always has


@pytest.mark.parametrize(
    ("members", "flags", "names", "longest"),
    [(2, 1, 2, 34), (3, 1, 1, 34), (2, 2, 1, 34), (2, 1, 1, 35), (2, 1, 0, 0), (6, 3, 3, 40)],
)
def test_size_check_refuses_an_unsupported_shape(
    capsys: pytest.CaptureFixture[str], members: int, flags: int, names: int, longest: int
) -> None:
    code = size_check.main(
        [
            *SUPPORTED,
            "--case-ref",
            "r",
            "--revision",
            "1",
            "--members",
            str(members),
            "--flags",
            str(flags),
            "--distinct-names",
            str(names),
            "--longest-bytes",
            str(longest),
        ]
    )
    out = capsys.readouterr().out
    assert code == 1 and "supported=false fits=false" in out  # never an unconditional pass


def _labelled(prompt: list[str], longest: int) -> list[str]:
    shape = ["--members", "2", "--flags", "1", "--distinct-names", "1"]
    return [*SUPPORTED, "--case-ref", "r", "--revision", "1", *shape, *prompt,
            "--longest-bytes", str(longest)]  # fmt: skip


def test_size_check_bounds_a_long_name_for_the_direct_prompt_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert size_check.main(_labelled(["--prompt", "direct"], 128)) == 0
    out = capsys.readouterr().out
    assert "direct=10093 limit=20000 fits=true" in out
    fields = dict(f.split("=") for f in out.split()[1:])
    assert fields["prompt"] == "direct" and fields["fits"] == "true"
    assert int(fields["direct"]) <= size_check.TPM and "a5" not in fields  # A5 isn't bounded here


@pytest.mark.parametrize(
    ("prompt", "longest"), [(["--prompt", "direct"], 129), ([], 116), (["--prompt", "both"], 35)]
)
def test_size_check_keeps_a5_at_the_short_bound(
    capsys: pytest.CaptureFixture[str], prompt: list[str], longest: int
) -> None:
    assert size_check.main(_labelled(prompt, longest)) == 1
    assert "supported=false fits=false" in capsys.readouterr().out


def test_size_check_counts_screening_expansion() -> None:
    plain = asyncio.run(size_check.bound(34, redact=False))
    redacted = asyncio.run(size_check.bound(34))
    assert redacted["a5"] > plain["a5"] and redacted["direct"] > plain["direct"]


def test_size_check_refuses_over_the_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(size_check, "TPM", 9_000)  # below the measured worst case
    code = size_check.main(
        [
            *SUPPORTED,
            "--case-ref",
            "r",
            "--revision",
            "1",
            "--members",
            "2",
            "--flags",
            "1",
            "--distinct-names",
            "1",
            "--longest-bytes",
            "34",
        ]
    )
    assert code == 1 and "fits=false" in capsys.readouterr().out


# --- Reconciliation: bound to the expected run, and never permission to continue ----------

RID = run_id(TENANT, INV, 2, 0)
REF = run_ref(RID)


def _snapshot(*reservations: dict[str, Any], state: str = "CLOSED") -> dict[str, Any]:
    run = {"id": str(RID), "state": state, "outcome": "DRAFTED"}
    other = {"id": str(run_id(TENANT, INV, 1, 0)), "state": "CLOSED", "outcome": "INCOMPLETE"}
    docs = {f"res:{r['id']}": {"run_id": str(RID), **r} for r in reservations}
    return {"devrun:a": run, "devrun:b": other, "month:2026-12": {"enabled": False}, **docs}


def _res(res_id: str, operation: str, state: str = "SETTLED") -> dict[str, Any]:
    return {
        "id": res_id,
        "operation": operation,
        "state": state,
        "actual_cost": 1,
        "prompt_tokens": 1,
        "completion_tokens": 1,
    }


def _summary(calls: str, **overrides: str) -> str:
    fields = {
        "run_ref": REF,
        "prompt": "dup-investigate-a5/6",
        "outcome": "DRAFTED",
        "code": "none",
        "failures": "none",
        "lookup": "released",
        "lookup_member": "flag_later",
        "registered": "committed",
        "request2_binds_lookup": "true",
        "calls": calls,
    }
    fields.update(overrides)
    return "agent.run_summary " + " ".join(f"{k}={v}" for k, v in fields.items())


FULL = ",".join(
    [
        f"s:shield:{call_ref('s1')}",
        f"s:pii:{call_ref('p1')}",
        f"1:chat:{call_ref('c1')}",
        f"2:chat:{call_ref('c2')}",
    ]
)
RESERVATIONS = (_res("s1", "shield"), _res("p1", "pii"), _res("c1", "chat"), _res("c2", "chat"))


def _reconcile(entities: dict[str, Any], line: str, ref: str = REF) -> dict[str, Any]:
    return reconcile_calls.reconcile(entities, line, ref, "dup-investigate-a5/6")


def test_a_complete_run_reconciles() -> None:
    result = _reconcile(_snapshot(*RESERVATIONS), _summary(FULL))
    assert result["status"] == "complete" and result["matched"] == 4 and result["unverified"] == 0


def test_evidence_for_another_run_is_refused() -> None:
    assert _reconcile(_snapshot(*RESERVATIONS), _summary(FULL), ref="0" * 16)["code"] == "run_count"
    line = _summary(FULL, run_ref="f" * 16)
    assert _reconcile(_snapshot(*RESERVATIONS), line)["code"] == "wrong_run"
    line = _summary(FULL, prompt="dup-investigate/6")
    assert _reconcile(_snapshot(*RESERVATIONS), line)["code"] == "wrong_run"


def test_missing_fields_or_no_line_are_refused() -> None:
    cut = _summary(FULL).replace(" registered=committed", "")
    assert _reconcile(_snapshot(*RESERVATIONS), cut)["code"] == "fields"
    assert _reconcile(_snapshot(*RESERVATIONS), "")["code"] == "no_evidence"


def test_empty_evidence_and_trails_are_diagnostics_never_success() -> None:
    assert _reconcile(_snapshot(), _summary("none"))["status"] == "diagnostic"
    trail = f"agent.run_trail run_ref={REF} prompt=dup-investigate-a5/6 calls=none"
    assert _reconcile(_snapshot(), trail)["status"] == "diagnostic"
    # A reservation the evidence doesn't name is never explained away as a diagnostic.
    untraced = _reconcile(_snapshot(_res("c1", "chat", "RELEASED")), trail)
    assert (untraced["status"], untraced["code"]) == ("fail", "unverified")


@pytest.mark.parametrize(("unknown", "operation"), [("c2", "chat"), ("p1", "pii")])
def test_a_matched_unknown_stops_the_session(unknown: str, operation: str) -> None:
    reservations = [
        _res(r["id"], r["operation"], "UNKNOWN" if r["id"] == unknown else "SETTLED")
        for r in RESERVATIONS
    ]
    result = _reconcile(_snapshot(*reservations), _summary(FULL))
    assert (result["status"], result["code"], result["unknown"]) == ("stop", "unknown_or_sent", 1)
    assert result["unverified"] == 0  # matched, and still a stop


def test_an_untraced_reservation_is_unverified_and_an_open_run_stops() -> None:
    extra = (*RESERVATIONS, _res("c3", "chat"))
    assert _reconcile(_snapshot(*extra), _summary(FULL))["code"] == "unverified"
    open_run = _reconcile(_snapshot(*RESERVATIONS, state="CLOSING"), _summary(FULL))
    assert (open_run["status"], open_run["code"]) == ("stop", "run_open")


def test_a_drafted_run_with_an_operation_neither_prompt_makes_stops() -> None:
    extra = FULL + f",s:embeddings:{call_ref('e1')}"
    result = _reconcile(_snapshot(*RESERVATIONS, _res("e1", "embeddings")), _summary(extra))
    assert (result["status"], result["code"]) == ("stop", "evidence_operations")


def test_a_lookup_that_was_never_released_is_a_known_value() -> None:
    line = _summary(FULL, outcome="INCOMPLETE", code="model_malformed", lookup="not_released")
    result = _reconcile(_snapshot(*RESERVATIONS), line)
    assert (result["status"], result["code"]) == ("stop", "outcome_model_malformed")


def test_a_drafted_summary_naming_validator_failures_never_completes() -> None:
    result = _reconcile(_snapshot(*RESERVATIONS), _summary(FULL, failures="binding"))
    assert (result["status"], result["code"]) == ("stop", "evidence_failures")


def test_a_refused_draft_keeps_every_validator_code() -> None:
    line = _summary(FULL, outcome="INCOMPLETE", code="citation_invalid", failures="binding,truth")
    result = _reconcile(_snapshot(*RESERVATIONS), line)
    assert (result["status"], result["code"]) == ("stop", "outcome_citation_invalid")


def test_a_refused_draft_stops_with_the_validators_code_kept() -> None:
    line = _summary(FULL, outcome="INCOMPLETE", code="citation_invalid", failures="binding")
    result = _reconcile(_snapshot(*RESERVATIONS), line)
    assert (result["status"], result["code"]) == ("stop", "outcome_citation_invalid")


def test_the_size_check_limit_is_the_deployed_chat_capacity() -> None:
    ai = (Path(__file__).parents[2] / "infra/stacks/platform/ai.tf").read_text(encoding="utf-8")
    capacity = re.search(r"chat_model\s*=\s*\{[^}]*capacity = (\d+)", ai)
    assert capacity is not None and int(capacity.group(1)) * 1_000 == size_check.TPM == 20_000


def test_an_unexpected_outcome_stops_the_session() -> None:
    line = _summary(FULL, outcome="INCOMPLETE", code="model_malformed")
    result = _reconcile(_snapshot(*RESERVATIONS), line)
    assert (result["status"], result["code"]) == ("stop", "outcome_model_malformed")


TRAIL = f"agent.run_trail run_ref={REF} prompt=dup-investigate-a5/6 calls=1:chat:{call_ref('c1')}"


@pytest.mark.parametrize("state", ["UNKNOWN", "SENT"])
def test_a_trail_with_an_unknown_or_sent_call_stops_never_diagnostic(state: str) -> None:
    result = _reconcile(_snapshot(_res("c1", "chat", state)), TRAIL)
    assert (result["status"], result["code"]) == ("stop", "unknown_or_sent")


def test_no_calls_with_an_unknown_reservation_stops() -> None:
    result = _reconcile(_snapshot(_res("c9", "chat", "UNKNOWN")), _summary("none"))
    assert (result["status"], result["code"], result["unknown"]) == ("stop", "unknown_or_sent", 1)


def test_a_run_row_holding_unknown_or_open_money_stops() -> None:
    for held in ({"unknown": 1}, {"open": 1}):
        entities = _snapshot(*RESERVATIONS)
        entities["devrun:a"] = {**entities["devrun:a"], **held}
        result = _reconcile(entities, _summary(FULL))
        assert (result["status"], result["code"]) == ("stop", "run_holds"), held


def test_a_diagnostic_needs_every_reservation_settled_or_released() -> None:
    released = _reconcile(_snapshot(_res("c1", "chat", "RELEASED")), TRAIL)
    assert released["status"] == "diagnostic"


def test_size_check_refuses_names_outside_the_synthetic_character_set(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = size_check.main(
        [
            "--plain-names",
            "0",
            "--case-ref",
            "r",
            "--revision",
            "1",
            "--members",
            "2",
            "--flags",
            "1",
            "--distinct-names",
            "1",
            "--longest-bytes",
            "34",
        ]
    )
    assert code == 1 and "supported=false fits=false" in capsys.readouterr().out


def test_the_bound_takes_the_larger_of_the_longest_codes_and_the_largest_offer() -> None:
    # The longest codes lengthen the facts; the usual ones let every claim hold, which makes
    # the offered schema largest. Call 1 has no schema, so the longest codes win there.
    plain = asyncio.run(size_check.bound(34, redact=False, longest_codes=False))
    both = asyncio.run(size_check.bound(34, redact=False))
    assert both["call1"] > plain["call1"]
    assert all(both[k] >= plain[k] for k in ("call2", "a5", "direct"))


def test_the_bound_covers_quotes_with_the_longest_codes_and_still_fits() -> None:
    worst = asyncio.run(size_check.bound(34))  # quotes, backslashes, redaction, longest codes
    assert worst["a5"] <= size_check.TPM and worst["direct"] <= size_check.TPM


@pytest.mark.parametrize(
    ("name", "plain"),
    [
        ("Synthetic Planted 2026-12 001 Ltd", True),
        ("Synthetic <Planted> Ltd", False),
        ('Say "Hi" Ltd', False),
        ("Tab\tLtd", False),
        ("Café Ltd", False),
    ],
)
def test_only_the_synthetic_character_set_is_plain(name: str, plain: bool) -> None:
    assert plain_name(name) is plain


# --- Reconciliation: one unambiguous line and the supported shape's evidence (R230-02) ---


def _direct(entities: dict[str, Any], line: str) -> dict[str, Any]:
    return reconcile_calls.reconcile(entities, line, REF, "dup-investigate/6")


DIRECT_CALLS = ",".join([f"s:shield:{call_ref('s1')}", f"s:pii:{call_ref('p1')}",
                         f"1:chat:{call_ref('c1')}"])  # fmt: skip
DIRECT_RES = (_res("s1", "shield"), _res("p1", "pii"), _res("c1", "chat"))
DIRECT_FIELDS = {"prompt": "dup-investigate/6", "lookup": "none", "lookup_member": "none",
                 "request2_binds_lookup": "false"}  # fmt: skip
DIRECT_LINE = _summary(DIRECT_CALLS, **DIRECT_FIELDS)


def test_a_complete_direct_run_reconciles_without_a_lookup() -> None:
    result = _direct(_snapshot(*DIRECT_RES), DIRECT_LINE)
    assert (result["status"], result["matched"]) == ("complete", 3), result


def test_more_than_one_evidence_line_is_refused() -> None:
    two = _summary(FULL) + "\n" + _summary(FULL)
    assert _reconcile(_snapshot(*RESERVATIONS), two)["code"] == "lines"
    assert _reconcile(_snapshot(*RESERVATIONS), _summary(FULL) + "\n\n")["status"] == "complete"


@pytest.mark.parametrize(
    "line",
    [
        _summary(FULL) + " lookup_member=flag_later",  # a repeated key
        _summary(FULL) + " extra",  # a part without a value
        _summary(FULL, lookup_member="flag_middle"),
        _summary(FULL, registered="yes"),
        _summary(FULL, request2_binds_lookup="True"),
        _summary(FULL, lookup="maybe"),
        _summary(FULL, outcome="drafted"),
        _summary(FULL, code="Bad-Code"),
        _summary(FULL, failures="spelling"),
        _summary(FULL, failures="binding,"),
        _summary(FULL, failures="reasoningbinding"),  # two codes run together
        _summary(FULL.replace(":chat:", ":chat:x", 1)),
        _summary(FULL.replace("s:shield:", "s:other:", 1)),
    ],
)
def test_a_summary_with_repeated_unknown_or_malformed_fields_is_refused(line: str) -> None:
    result = _reconcile(_snapshot(*RESERVATIONS), line)
    assert (result["status"], result["code"]) == ("fail", "fields"), line


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"lookup_member": "flag_earlier"}, "evidence_lookup"),
        ({"lookup_member": "other"}, "evidence_lookup"),
        ({"lookup": "refused"}, "evidence_lookup"),
        ({"request2_binds_lookup": "false"}, "evidence_lookup"),
        ({"registered": "none"}, "evidence_registered"),
    ],
)
def test_an_a5_draft_without_the_expected_lookup_or_registration_stops(
    overrides: dict[str, str], code: str
) -> None:
    result = _reconcile(_snapshot(*RESERVATIONS), _summary(FULL, **overrides))
    assert (result["status"], result["code"]) == ("stop", code), overrides


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"lookup": "released", "lookup_member": "flag_later"}, "evidence_lookup"),
        ({"request2_binds_lookup": "true"}, "evidence_lookup"),
        ({"registered": "none"}, "evidence_registered"),
    ],
)
def test_a_direct_draft_with_a_lookup_or_without_registration_stops(
    overrides: dict[str, str], code: str
) -> None:
    line = _summary(DIRECT_CALLS, **{**DIRECT_FIELDS, **overrides})
    result = _direct(_snapshot(*DIRECT_RES), line)
    assert (result["status"], result["code"]) == ("stop", code), overrides


@pytest.mark.parametrize(
    ("calls", "reservations"),
    [
        # No screening at all: both screening calls and their reservations removed.
        (",".join([f"1:chat:{call_ref('c1')}", f"2:chat:{call_ref('c2')}"]),
         (_res("c1", "chat"), _res("c2", "chat"))),
        # Screening without PII.
        (FULL.replace(f"s:pii:{call_ref('p1')},", ""), (RESERVATIONS[0], *RESERVATIONS[2:])),
        # One chat where A5 makes two.
        (FULL.replace(f",2:chat:{call_ref('c2')}", ""), RESERVATIONS[:3]),
        # Screening only after the first chat.
        (",".join([f"1:chat:{call_ref('c1')}", f"s:shield:{call_ref('s1')}",
                   f"s:pii:{call_ref('p1')}", f"2:chat:{call_ref('c2')}"]), RESERVATIONS),
    ],
)  # fmt: skip
def test_an_a5_draft_without_the_expected_calls_stops(
    calls: str, reservations: tuple[dict[str, Any], ...]
) -> None:
    result = _reconcile(_snapshot(*reservations), _summary(calls))
    assert (result["status"], result["code"]) == ("stop", "evidence_calls"), calls


def test_a_direct_draft_with_a_second_chat_stops() -> None:
    calls = DIRECT_CALLS + f",2:chat:{call_ref('c2')}"
    line = DIRECT_LINE.replace(DIRECT_CALLS, calls)
    result = _direct(_snapshot(*DIRECT_RES, _res("c2", "chat")), line)
    assert (result["status"], result["code"]) == ("stop", "evidence_calls")


@pytest.mark.parametrize("released", ["p1", "s1", "c2"])
def test_a_draft_with_a_released_reservation_stops(released: str) -> None:
    reservations = [
        _res(r["id"], r["operation"], "RELEASED" if r["id"] == released else "SETTLED")
        for r in RESERVATIONS
    ]
    result = _reconcile(_snapshot(*reservations), _summary(FULL))
    assert (result["status"], result["code"]) == ("stop", "evidence_settled"), released


def test_the_tool_exits_non_zero_on_two_lines(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"entities": _snapshot(*RESERVATIONS)}), encoding="utf-8")
    summary = tmp_path / "line.txt"
    args = ["--snapshot", str(snapshot), "--summary", str(summary), "--run-ref", REF,
            "--prompt", "dup-investigate-a5/6"]  # fmt: skip
    summary.write_text(_summary(FULL) + "\n", encoding="utf-8")
    assert reconcile_calls.main(args) == 0
    summary.write_text(_summary(FULL) + "\n" + _summary(FULL) + "\n", encoding="utf-8")
    assert reconcile_calls.main(args) == 1
    assert "status=fail code=lines" in capsys.readouterr().out


# --- Refusals never echo input (R230-04) ------------------------------------------------

MARKER = "0123456789abcdef0123456789abcdeZ"  # synthetic: 32 characters, not quite a UUID


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("run-ref", {**RUN_VALUE, "investigation": MARKER}),
        ("run-ref", {**RUN_VALUE, "tenant": {"nested": MARKER}}),
        ("run-ref", {**RUN_VALUE, "run_no": MARKER}),
        ("approval", RUN_VALUE),  # no longer a kind
        ("subject", {"tenant": MARKER}),
        (MARKER, RUN_VALUE),
    ],
)
def test_a_digest_refusal_is_a_fixed_code_on_both_streams(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, value: Any
) -> None:
    code, out, err = _digest(kind, value, monkeypatch, capsys)
    assert (code, out) == (2, "")
    assert MARKER not in err and MARKER.lower() not in err
    assert re.fullmatch(r"digests: refused \([a-z_]+\)\n", err), err


def test_malformed_json_is_refused_without_echo(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO('{"tenant": "' + MARKER))
    assert digests.main(["run-ref"]) == 2
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "digests: refused (json)\n")


def test_the_collector_allows_exactly_the_agents_refusal_codes() -> None:
    from pathlib import Path

    from spa.agent.ports import AgentRefusal

    forms = Path("scripts/hosted/agent-check-forms.sh").read_text(encoding="utf-8")
    [listed] = re.findall(r"^refusals='([a-z_|]+)'$", forms, re.MULTILINE)
    assert set(listed.split("|")) == {r.value for r in AgentRefusal}


# --- The rule lookup's field: the current line layout and the rule prompt's shape ---------


def _ruled(line: str, rules: str, texts: str = "2") -> str:
    # The current layout: the rule lookups, then how many supplier texts were screened.
    return line.replace(" calls=", f" rules={rules} texts={texts} calls=", 1)


RULE_FIELDS = {**DIRECT_FIELDS, "prompt": "dup-investigate-rule/1"}
RULE_LINE = _summary(FULL, **RULE_FIELDS)


def _rule(entities: dict[str, Any], line: str) -> dict[str, Any]:
    return reconcile_calls.reconcile(entities, line, REF, "dup-investigate-rule/1")


def test_a_line_with_the_rules_field_reconciles_as_the_earlier_layout_does() -> None:
    result = _reconcile(_snapshot(*RESERVATIONS), _ruled(_summary(FULL), "none"))
    assert (result["status"], result["matched"]) == ("complete", 4), result


@pytest.mark.parametrize("rules", ["duplicate_recovery:3", "credit_note:0"])
def test_a_rule_run_with_its_lookup_reconciles(rules: str) -> None:
    result = _rule(_snapshot(*RESERVATIONS), _ruled(RULE_LINE, rules))
    assert (result["status"], result["matched"]) == ("complete", 4), result


A5, RULE = "dup-investigate-a5/6", "dup-investigate-rule/1"


@pytest.mark.parametrize(
    ("line", "prompt", "outcome"),
    [
        (_ruled(RULE_LINE, "none"), RULE, ("stop", "evidence_lookup")),  # the lookup never ran
        (RULE_LINE, RULE, ("stop", "evidence_lookup")),  # a layout without the field
        (_ruled(_summary(FULL), "duplicate_recovery:1"), A5, ("stop", "evidence_lookup")),
        (_ruled(RULE_LINE, "invented_topic:1"), RULE, ("fail", "fields")),
        (_ruled(RULE_LINE, "duplicate_recovery:x"), RULE, ("fail", "fields")),
    ],
    ids=["no-lookup", "no-field", "a5-with-rules", "unknown-topic", "bad-count"],
)
def test_a_rule_lookup_out_of_shape_is_refused(
    line: str, prompt: str, outcome: tuple[str, str]
) -> None:
    result = reconcile_calls.reconcile(_snapshot(*RESERVATIONS), line, REF, prompt)
    assert (result["status"], result["code"]) == outcome, result


# --- Nothing to screen: no supplier text and an empty question, so no screening call ------

EMPTY_CALLS = f"1:chat:{call_ref('c1')},2:chat:{call_ref('c2')}"
EMPTY_RES = (_res("c1", "chat"), _res("c2", "chat"))
EMPTY_LINE = _ruled(_summary(EMPTY_CALLS, **RULE_FIELDS), "duplicate_recovery:0", "0")
SHIELDED_CALLS = f"s:shield:{call_ref('s1')},{EMPTY_CALLS}"


def _shield(records: int | None = 1, quota_units: int | None = 1) -> dict[str, Any]:
    return {**_res("s1", "shield"), "records": records, "quota_units": quota_units}


def test_an_empty_input_rule_run_reconciles_with_two_chats_and_no_screening() -> None:
    result = _rule(_snapshot(*EMPTY_RES), EMPTY_LINE)
    assert (result["status"], result["matched"], result["settled"]) == ("complete", 2, 2), result


@pytest.mark.parametrize(
    ("line", "prompt", "reservations"),
    [
        # Text was screened and shown, yet neither check ran.
        (_ruled(_summary(EMPTY_CALLS, **RULE_FIELDS), "duplicate_recovery:0"), RULE, EMPTY_RES),
        # Only an explicit count of zero establishes that nothing needed screening.
        (_summary(EMPTY_CALLS, **RULE_FIELDS), RULE, EMPTY_RES),
        (_ruled(_summary(EMPTY_CALLS, **RULE_FIELDS), "duplicate_recovery:0", "none"), RULE,
         EMPTY_RES),
        # Nothing to screen, yet a check was sent: the planner never sends one now.
        (_ruled(_summary(SHIELDED_CALLS, **RULE_FIELDS), "duplicate_recovery:0", "0"), RULE,
         (_shield(), *EMPTY_RES)),
        (_ruled(_summary(FULL, **RULE_FIELDS), "duplicate_recovery:0", "0"), RULE,
         (_shield(), *RESERVATIONS[1:])),
        # The exception is the rule route's alone.
        (_ruled(_summary(EMPTY_CALLS), "none", "0"), A5, EMPTY_RES),
        # One chat where the rule route makes two.
        (_ruled(_summary(f"1:chat:{call_ref('c1')}", **RULE_FIELDS), "duplicate_recovery:0", "0"),
         RULE, EMPTY_RES[:1]),
    ],
    ids=["text-without-screening", "earlier-layout", "texts-none", "shield-without-text",
         "shield-and-pii-without-text", "a5-without-text", "one-chat"],
)  # fmt: skip
def test_a_run_without_its_mandatory_screening_stops(
    line: str, prompt: str, reservations: tuple[dict[str, Any], ...]
) -> None:
    result = reconcile_calls.reconcile(_snapshot(*reservations), line, REF, prompt)
    assert (result["status"], result["code"]) == ("stop", "evidence_calls"), result


@pytest.mark.parametrize(
    ("line", "reservations", "code"),
    [
        (_ruled(_summary(EMPTY_CALLS, **RULE_FIELDS), "none", "0"), EMPTY_RES, "evidence_lookup"),
        (_ruled(_summary(EMPTY_CALLS, **RULE_FIELDS, registered="none"), "duplicate_recovery:0",
                "0"), EMPTY_RES, "evidence_registered"),
        (EMPTY_LINE, (_res("c1", "chat"), _res("c2", "chat", "UNKNOWN")), "unknown_or_sent"),
        (EMPTY_LINE, (_res("c1", "chat"), _res("c2", "chat", "SENT")), "unknown_or_sent"),
    ],
    ids=["no-lookup", "not-registered", "unknown-chat", "sent-chat"],
)  # fmt: skip
def test_an_empty_input_run_keeps_every_other_check(
    line: str, reservations: tuple[dict[str, Any], ...], code: str
) -> None:
    result = _rule(_snapshot(*reservations), line)
    assert (result["status"], result["code"]) == ("stop", code), result


def test_a_line_with_the_rules_field_but_no_text_count_is_refused() -> None:
    line = _summary(FULL, **RULE_FIELDS).replace(" calls=", " rules=credit_note:0 calls=", 1)
    assert _rule(_snapshot(*RESERVATIONS), line)["code"] == "fields"
