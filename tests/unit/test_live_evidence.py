"""The live run's evidence: the lookup judged against the flag, and the summary line."""

import json
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from spa.agent.pack import Entry, Lookup, ModelInputManifest, Relation
from spa.agent.prompts import A5, DIRECT, RULE
from spa.agent.runner import RefusedDraft, RunOutput
from spa.app.ai import AiOperation, CallTrace, run_ref
from spa.app.case_file import RunUsage
from spa.domain.states import InvestigationState
from spa.live import lookup_member, refused_line, run_summary

RUN = UUID("55555555-5555-4555-8555-555555555555")
USAGE = RunUsage(model=None, model_calls=2, tool_calls=4, prompt_tokens=None,
                 completion_tokens=None, reasoning_tokens=None, reserved_micro=None,
                 settled_micro=None, latency_ms=None)  # fmt: skip


def _entry(ref: str, evidence: str) -> Entry:
    return Entry(ref, "gross", evidence, "money", "GBP", {"gbp_minor": 1})


def _out(lookup: str | None, flags: int = 1, request_no: int = 2) -> RunOutput:
    relations = [Relation(f"f{i}", role, m) for i in range(1, flags + 1)
                 for role, m in (("earlier", "p1"), ("later", "p2"))]  # fmt: skip
    manifest = ModelInputManifest(
        RUN, request_no, (_entry("p1", "ev-earlier"), _entry("p2", "ev-later")), tuple(relations)
    )
    found = None if lookup is None else cast(Any, SimpleNamespace(evidence_id=lookup))
    return RunOutput(InvestigationState.DRAFTED, None, (), None, manifest, found, USAGE, None)


def test_lookup_member_uses_the_flags_later_relation() -> None:
    assert lookup_member(_out("ev-later")) == "flag_later"
    assert lookup_member(_out("ev-earlier")) == "flag_earlier"
    assert lookup_member(_out("ev-elsewhere")) == "other"
    assert lookup_member(_out("ev-later", flags=2)) == "ambiguous"
    assert lookup_member(_out(None)) == "none"


def test_evidence_lines_hold_only_codes_counts_and_masked_refs() -> None:
    ops = (AiOperation.SHIELD, AiOperation.PII, AiOperation.CHAT, AiOperation.CHAT)
    trail = [CallTrace(ch * 16, op) for ch, op in zip("abcd", ops, strict=True)]
    line = run_summary(RUN, A5.version, _out("ev-later"), trail, registered=True)
    assert re.fullmatch(r"agent\.run_summary( [a-z0-9_]+=[A-Za-z0-9_:,/.\-]+)+", line), line
    fields = dict(f.split("=", 1) for f in line.split(" ")[1:])
    assert list(fields) == [
        "run_ref", "prompt", "outcome", "code", "failures", "lookup", "lookup_member",
        "registered", "request2_binds_lookup", "rules", "texts", "calls",
    ]  # fmt: skip
    assert fields["failures"] == "none"
    assert fields["run_ref"] == run_ref(RUN) and re.fullmatch(r"[0-9a-f]{16}", fields["run_ref"])
    assert (
        fields["calls"]
        == f"s:shield:{'a' * 16},s:pii:{'b' * 16},1:chat:{'c' * 16},2:chat:{'d' * 16}"
    )
    assert (fields["lookup"], fields["lookup_member"], fields["registered"]) == (
        "released", "flag_later", "committed",
    )  # fmt: skip
    assert fields["request2_binds_lookup"] == "true"
    assert str(RUN) not in line and "ev-later" not in line
    assert not re.search(r"[=:,][pf]\d+(?![0-9a-f])", line)  # no case refs


def test_a_rule_run_logs_each_lookups_topic_and_count_but_no_ref() -> None:
    out = _out(None)
    assert out.manifest is not None
    found = replace(
        out, manifest=replace(out.manifest, lookups=(Lookup("duplicate_recovery", "p2", 3),))
    )
    gap = replace(out, manifest=replace(out.manifest, lookups=(Lookup("credit_note", "p2", 0),)))
    for run, expected in ((found, "duplicate_recovery:3"), (gap, "credit_note:0"), (out, "none")):
        line = run_summary(RUN, RULE.version, run, [], registered=False)
        assert dict(f.split("=", 1) for f in line.split(" ")[1:])["rules"] == expected
        assert not re.search(r"[=:,][pf]\d+(?![0-9a-f])", line)


def test_the_line_counts_the_distinct_texts_screened_and_none_for_a_published_case() -> None:
    out = _out(None)
    assert out.manifest is not None
    texts = (Entry("t1", "supplier_name", "ev-earlier", "text", None, "[screened]"),
             Entry("t1", "supplier_name", "ev-later", "text", None, "[screened]"),
             Entry("t2", "supplier_name", "ev-later", "text", None, "[screened]"))  # fmt: skip
    sent = replace(out, manifest=replace(out.manifest, entries=out.manifest.entries + texts))
    for run, expected in ((sent, "2"), (out, "0"), (replace(out, manifest=None), "none")):
        line = run_summary(RUN, RULE.version, run, [], registered=False)
        assert dict(f.split("=", 1) for f in line.split(" ")[1:])["texts"] == expected


def test_summary_without_registration_or_lookup() -> None:
    line = run_summary(RUN, DIRECT.version, _out(None, request_no=1), [], registered=False)
    fields = dict(f.split("=", 1) for f in line.split(" ")[1:])
    assert (fields["lookup"], fields["registered"], fields["calls"]) == ("none", "none", "none")
    assert fields["request2_binds_lookup"] == "false"


def test_a_refused_draft_names_the_validators_codes() -> None:
    refused = replace(
        _out("ev-later"), state=InvestigationState.INCOMPLETE, code="citation_invalid",
        failure_codes=("binding",),
    )  # fmt: skip
    line = run_summary(RUN, A5.version, refused, [], registered=False)
    fields = dict(f.split("=", 1) for f in line.split(" ")[1:])
    assert (fields["code"], fields["failures"]) == ("citation_invalid", "binding")


def test_an_a5_lookup_that_was_never_released_is_not_called_a_refusal() -> None:
    # Call 1 answered without a usable tool call: nothing was refused, nothing was released.
    unreleased = replace(_out(None), state=InvestigationState.INCOMPLETE, code="model_malformed")
    refused = replace(_out(None), state=InvestigationState.INCOMPLETE, code="out_of_scope")
    lookups = []
    for out in (unreleased, refused):
        line = run_summary(RUN, A5.version, out, [], registered=False)
        lookups.append(dict(f.split("=", 1) for f in line.split(" ")[1:])["lookup"])
    assert lookups == ["not_released", "refused"]


def test_a_refused_synthetic_draft_has_its_own_line_with_the_draft() -> None:
    draft = {"assessment": "possible_duplicate", "claims": [
        {"id": "k1", "predicate": "no_credit", "subject": "p2", "object": None}]}  # fmt: skip
    checks = (("visibility", "k1"), ("one_sided", None))
    line = refused_line(RUN, A5.version, RefusedDraft(draft, "visibility", "k1", checks))
    head, _, body = line.partition(" draft=")
    assert head == f"agent.refused_draft run_ref={run_ref(RUN)} prompt={A5.version} " + (
        "rule=visibility at=k1 checks=visibility:k1,one_sided:none"
    )
    assert json.loads(body) == draft and "\n" not in line and str(RUN) not in line
    whole = refused_line(RUN, A5.version, RefusedDraft(draft, "completeness", None))
    assert " at=none checks=none " in whole
