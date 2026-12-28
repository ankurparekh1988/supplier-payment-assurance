"""The local draft loop: the worker's runner on made-up cases, with only chat sent."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts.hosted import draft_loop

from spa.adapters.metered import CHAT_PATH
from tests.unit.agent.rig import answer, calls, tool_call
from tests.unit.agent.test_citations import GOOD
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential

ENDPOINT = "https://synthetic.openai.azure.com"
WRONG = {**GOOD, "claims": [{**GOOD["claims"][0], "predicate": "different_gross"},
                            *GOOD["claims"][1:]]}  # fmt: skip


def _model(drafts: list[dict[str, Any]], paths: list[str]) -> httpx.MockTransport:
    """A chat model that looks the later payment up when offered the tool, then drafts."""

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.lstrip("/"))
        if "tools" in json.loads(request.content):
            body = calls(tool_call(arguments='{"payment_ref":"p2"}'))
        else:
            body = answer(drafts.pop(0) if drafts else GOOD)
        return httpx.Response(200, content=fixtures.body(body))

    return httpx.MockTransport(respond)


async def _loop(argv: list[str], drafts: list[dict[str, Any]]) -> tuple[int, list[str]]:
    paths: list[str] = []
    args = draft_loop.parse_args(["--endpoint", ENDPOINT, "--deployment", "chat", *argv])
    code = await draft_loop.loop(
        args, transport=_model(drafts, paths), credential=FakeCredential([])
    )
    return code, paths


async def test_every_case_reaches_the_model_on_both_prompts(tmp_path: Path) -> None:
    out = tmp_path / "attempts.jsonl"
    code, paths = await _loop(["--runs", "1", "--out", str(out)], [])
    records = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["case"], r["prompt"]) for r in records] == [
        (c, p) for c in draft_loop.CASES for p in ("a5", "direct")
    ]
    # No case is refused before the model: A5 makes both calls, direct its one.
    assert [r["chat_calls"] for r in records] == [2, 1] * len(draft_loop.CASES)
    assert set(paths) == {CHAT_PATH}  # Shield and PII never leave the machine
    assert all(r["code"] in (None, "citation_invalid") for r in records), records
    assert code == (0 if all(r["outcome"] == "DRAFTED" for r in records) else 1)


async def test_a_refused_draft_reports_every_failing_check(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = tmp_path / "attempts.jsonl"
    argv = ["--cases", "same_month", "--prompt", "direct", "--runs", "2", "--out", str(out)]
    code, _ = await _loop(argv, [WRONG, GOOD])
    first, second = (json.loads(line) for line in out.read_text().splitlines())
    # The reason still cites the false k1: completion never rewrites the model's choice.
    assert (first["outcome"], first["checks"]) == (
        "INCOMPLETE", ["truth:k1", "reasoning:reasoning[0]"],
    )  # fmt: skip
    assert first["draft"]["claims"][0] == WRONG["claims"][0] and first["cost_usd"] > 0
    stated = {**GOOD, "limitations": ["no_invoice_data", "no_remittance_data"]}
    assert (second["outcome"], second["checks"], second["draft"]) == ("DRAFTED", [], stated)
    printed = capsys.readouterr().out
    assert "draft_loop case=same_month prompt=direct passed=1/2\n" in printed
    assert code == 1


def test_a_token_is_never_sent_outside_an_azure_ai_origin() -> None:
    for endpoint in ("http://synthetic.openai.azure.com", "https://example.com",
                     "https://synthetic.openai.azure.com/openai"):  # fmt: skip
        with pytest.raises(ValueError, match="--endpoint"):
            draft_loop.parse_args(["--endpoint", endpoint, "--deployment", "chat"])


async def test_each_attempt_names_the_expected_assessment_and_whether_it_matched(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Judgement doesn't fail an attempt; it is reported beside the outcome.
    out = tmp_path / "attempts.jsonl"
    argv = ["--cases", "same_month,different_supplier", "--prompt", "direct", "--runs", "1",
            "--out", str(out)]  # fmt: skip
    await _loop(argv, [])
    same, different = (json.loads(line) for line in out.read_text().splitlines())
    assert (same["expected"], same["judged"]) == (["possible_duplicate"], True)
    assert different["expected"] == ["likely_legitimate"]
    assert different["judged"] is (
        different.get("draft", {}).get("assessment") == "likely_legitimate"
    )
    assert "draft_loop judged=" in capsys.readouterr().out


async def test_an_off_schema_answer_keeps_its_raw_text(tmp_path: Path) -> None:
    out = tmp_path / "attempts.jsonl"
    argv = ["--cases", "same_month", "--prompt", "direct", "--runs", "1", "--out", str(out)]
    await _loop(argv, [{"assessment": "possible_duplicate"}])
    [record] = (json.loads(line) for line in out.read_text().splitlines())
    assert (record["outcome"], record["code"]) == ("INCOMPLETE", "model_malformed")
    assert json.loads(record["raw"]) == {"assessment": "possible_duplicate"}


def test_a_local_case_mirrors_the_hosted_a5_pair_across_a_month_end() -> None:
    reads = draft_loop.CASES["month_end"]()
    first, second = reads.rows["case_members"]
    assert (first["payment_date"], second["payment_date"]) == (date(2026, 3, 28), date(2026, 4, 3))
    assert (first["period"], second["period"]) == (date(2026, 3, 1), date(2026, 4, 1))
    assert first["gross"] == second["gross"] and first["supplier_name"] == second["supplier_name"]
    assert draft_loop.EXPECTED["month_end"] == ("possible_duplicate", "undetermined")


def test_a_local_case_has_both_reversals_incomplete_like_e2_and_e3() -> None:
    reads = draft_loop.CASES["reversal_incomplete"]()
    first, second = reads.rows["case_members"]
    assert (first["reversal_status"], second["reversal_status"]) == ("INCOMPLETE",) * 2
    assert reads.rows["list_case_flags"][0]["reversal_status"] == "INCOMPLETE"
    assert draft_loop.EXPECTED["reversal_incomplete"] == ("possible_duplicate", "undetermined")


def test_the_documented_invocation_fits_its_default_maximum() -> None:
    # Seven cases, two prompts, three runs: 42 attempts.
    args = draft_loop.parse_args(["--endpoint", ENDPOINT, "--deployment", "chat"])
    assert len(args.cases) * len(args.prompts) * args.runs == 42 <= args.max
    with pytest.raises(SystemExit):
        draft_loop.parse_args(["--endpoint", ENDPOINT, "--deployment", "chat", "--max", "41"])
    small = ["--cases", "same_month", "--runs", "1", "--max", "2"]
    assert draft_loop.parse_args(["--endpoint", ENDPOINT, "--deployment", "chat", *small])


def test_an_unknown_call_is_never_reported_as_free() -> None:
    unknown = {"operation": "chat", "state": "UNKNOWN", "max_cost": 500, "actual_cost": None}
    settled = {"operation": "chat", "state": "SETTLED", "max_cost": 500, "actual_cost": 120}
    assert draft_loop.costs([unknown]) == {"cost_usd": 0.0, "unsettled_calls": 1,
                                           "cost_usd_max": 0.0005}  # fmt: skip
    assert draft_loop.costs([settled, unknown]) == {
        "cost_usd": 0.00012, "unsettled_calls": 1, "cost_usd_max": 0.00062,
    }  # fmt: skip
    assert draft_loop.costs([settled])["unsettled_calls"] == 0
