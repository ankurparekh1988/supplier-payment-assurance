"""The tool guard (design §9): order, bounds, release and logging, over a memory port."""

import asyncio
import json
import logging
import re
import time
from dataclasses import fields
from datetime import date
from typing import Any
from uuid import uuid4

import pytest

from spa.agent.guard import ToolGuard, ToolLimits, ToolRefusal, ToolResult
from spa.agent.pack import TextSlot
from spa.agent.ports import AgentRefusal, QualificationScope, RunBinding
from spa.agent.seal import SEAL
from spa.app.ai import ScreeningAdmission, screening_plan
from spa.domain.states import InvestigationState
from tests.unit.agent.example import P_A, P_B, RUN, world
from tests.unit.agent.memory import MemoryReads, binding, case_row, example_rows, member_row

R = AgentRefusal
MEMBERS = '{"template":"case_members"}'


def _detail(ref: object) -> str:
    return json.dumps({"template": "member_detail", "payment_ref": ref})


def _code(outcome: ToolResult | ToolRefusal) -> AgentRefusal:
    assert isinstance(outcome, ToolRefusal), outcome
    return outcome.code


def _guard(reads: MemoryReads | None = None, seconds: float = 60, **limits: int) -> ToolGuard:
    return ToolGuard(binding(seconds), reads or MemoryReads(), ToolLimits(**limits))


async def _members(rows: list[dict[str, Any]], **limits: int) -> ToolResult | ToolRefusal:
    return await _guard(MemoryReads().with_rows("case_members", rows), **limits).call(
        "query_payments", MEMBERS
    )


async def test_released_evidence_is_sealed_registered_and_refs_stable() -> None:
    w = world()
    guard = _guard()
    case = await guard.call("get_case", "{}")
    members = await guard.call("query_payments", MEMBERS)
    flags = await guard.call("list_case_flags", "{}")
    detail = await guard.call("query_payments", _detail("p2"))
    assert isinstance(case, ToolResult) and case.evidence == (w.case,)
    assert isinstance(members, ToolResult) and members.evidence == (w.a, w.b)
    assert members.slots == (TextSlot("t1", w.a.evidence_id, "supplier_name"),)
    assert isinstance(flags, ToolResult) and flags.evidence == (w.flag,)
    assert isinstance(detail, ToolResult) and detail.evidence == (w.b,)
    assert detail.slots == members.slots  # the same name keeps its slot
    assert dict(guard.registered) == w.registered
    assert guard.refs.issue("p", w.b.evidence_id) == "p2"  # issued by the guard, kept for the pack


async def test_order_of_checks_and_codes() -> None:
    # 1-5: each check refuses before any later one, and before anything is read.
    reads = MemoryReads()
    assert _code(await _guard(reads, calls=0).call("no_such_tool", "not json")) is R.TOOL_LIMIT
    assert _code(await _guard(reads, seconds=-1).call("no_such_tool", "x")) is R.RUN_DEADLINE
    guard = _guard(reads)
    assert _code(await guard.call("no_such_tool", "not json")) is R.TOOL_UNKNOWN
    invalid = [
        "not json",
        "[]",
        '{"a":NaN}',
        '{"template":"case_members","template":"case_members"}',  # a duplicate key
        '{"template":"case_members","extra":1}',
        '{"template":"case_members","payment_ref":"p1"}',
        '{"template":"member_detail"}',
        '{"template":"member_detail","payment_ref":3}',
        '{"template":"SELECT 1"}',
        MEMBERS + " " * 1_000,  # valid JSON over 1 KiB
    ]
    for raw in invalid:
        assert _code(await _guard(reads).call("query_payments", raw)) is R.ARGS_INVALID, raw
    assert _code(await _guard(reads).call("get_case", '{"case_id":"x"}')) is R.ARGS_INVALID
    for ref in ("p1", "c1", "x1", str(P_A)):  # nothing issued yet, or never a payment ref
        assert _code(await _guard(reads).call("query_payments", _detail(ref))) is R.OUT_OF_SCOPE
    assert reads.reads == []
    # 6: the locked read's own refusals pass through; a moved status is case_changed.
    for code in (R.ACTOR_REVOKED, R.CASE_NOT_VISIBLE, R.CASE_CHANGED, R.TOOL_FAILED):
        assert _code(await _guard(MemoryReads(refusal=code)).call("get_case", "{}")) is code
    moved = MemoryReads(status="INCOMPLETE")
    assert _code(await _guard(moved).call("get_case", "{}")) is R.CASE_CHANGED
    # 7-11 on member rows: rows, then bytes, class, provenance, untrusted text.
    names = [f"Supplier {i}" for i in range(4)]

    def rows(n: int, **changes: Any) -> list[dict[str, Any]]:
        return [member_row(uuid4(), i, supplier_name=names[i % 4], **changes) for i in range(n)]

    bad = {"restricted_class": "SCREENING", "provenance": "PUBLISHED"}
    assert _code(await _members(rows(51, **bad))) is R.ROW_LIMIT
    assert _code(await _members(rows(4, **bad), result_bytes=100)) is R.BYTE_LIMIT
    assert _code(await _members(rows(4, **bad))) is R.CLASS_MISMATCH
    assert _code(await _members(rows(4, provenance="PUBLISHED"))) is R.PROVENANCE
    assert _code(await _members(rows(4, credit_provenance="UNKNOWN"))) is R.PROVENANCE
    # A synthetic member alone never qualifies a mixed case (D1-A), whichever tool is first.
    mixed = MemoryReads(provenance="MIXED")
    for tool, raw in (("get_case", "{}"), ("query_payments", MEMBERS), ("list_case_flags", "{}")):
        assert _code(await _guard(mixed).call(tool, raw)) is R.PROVENANCE, tool
    assert _code(await _members(rows(4))) is R.UNTRUSTED_LIMIT
    assert isinstance(await _members(rows(3)), ToolResult)
    long_name = [member_row(P_A, 1, supplier_name="x" * 10_001)]  # over 10,000 UTF-16 units
    assert _code(await _members(long_name)) is R.UNTRUSTED_LIMIT


def _published(**member: Any) -> MemoryReads:
    """The example case wholly published, with ``member`` changes on its first member."""
    rows = {
        k: [r | {"provenance": "PUBLISHED"} if "provenance" in r else r for r in v]
        for k, v in example_rows().items()
    }
    rows["case_members"][0] |= member
    return MemoryReads(rows=rows, provenance="PUBLISHED")


async def test_a_wholly_published_case_releases_only_published_rows() -> None:
    # D1-A admits a case wholly published under a recorded open licence, like a synthetic one.
    for tool, raw in (("get_case", "{}"), ("query_payments", MEMBERS), ("list_case_flags", "{}")):
        assert isinstance(await _guard(_published()).call(tool, raw), ToolResult), tool
    # One class throughout: a synthetic row or credit in a published case is mixed, refused.
    synthetic_row = _published(provenance="SYNTHETIC")
    assert _code(await _guard(synthetic_row).call("query_payments", MEMBERS)) is R.PROVENANCE
    credit = _published(credit_payment_id=uuid4(), credit_provenance="SYNTHETIC")
    assert _code(await _guard(credit).call("query_payments", MEMBERS)) is R.PROVENANCE
    for unlicensed in ("UNKNOWN", "MIXED"):
        reads = MemoryReads(provenance=unlicensed)
        assert _code(await _guard(reads).call("get_case", "{}")) is R.PROVENANCE, unlicensed


async def test_a_refused_result_registers_nothing() -> None:
    guard = _guard(MemoryReads().with_rows("case_members", [member_row(P_A, 1, provenance="X")]))
    assert _code(await guard.call("query_payments", MEMBERS)) is R.PROVENANCE
    assert dict(guard.registered) == {}
    assert _code(await guard.call("query_payments", _detail("p1"))) is R.OUT_OF_SCOPE


async def test_rejected_calls_count_toward_the_bound() -> None:
    assert ToolLimits() == ToolLimits(calls=12, result_bytes=32 * 1024, run_bytes=128 * 1024)
    guard = _guard()
    for _ in range(6):
        assert _code(await guard.call("no_such_tool", "{}")) is R.TOOL_UNKNOWN
        assert _code(await guard.call("get_case", "[]")) is R.ARGS_INVALID
    assert _code(await guard.call("get_case", "{}")) is R.TOOL_LIMIT  # the 13th
    fresh = _guard()
    for _ in range(11):
        await fresh.call("no_such_tool", "{}")
    assert isinstance(await fresh.call("get_case", "{}"), ToolResult)  # the 12th


async def test_unknown_tool_is_logged_as_unknown(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="spa.agent"):
        await _guard().call("drop_all_payments", "{}")
    [record] = [r for r in caplog.records if r.name == "spa.agent"]
    assert "tool=unknown" in record.getMessage()
    assert "code=tool_unknown" in record.getMessage()
    assert "drop_all" not in caplog.text


async def test_deadline_applies_through_waits_and_fetches() -> None:
    slow = MemoryReads(delay=5)
    started = time.monotonic()
    assert _code(await _guard(slow, seconds=0.2).call("get_case", "{}")) is R.RUN_DEADLINE
    assert time.monotonic() - started < 2  # cut at the deadline, not after the wait
    assert slow.reads == [("get_case", {})]
    expired = MemoryReads()
    assert _code(await _guard(expired, seconds=-0.01).call("get_case", "{}")) is R.RUN_DEADLINE
    assert expired.reads == []


async def test_rows_and_bytes_never_truncate() -> None:
    over = [member_row(uuid4(), i, supplier_name=None) for i in range(51)]
    assert _code(await _members(over)) is R.ROW_LIMIT
    whole = await _members(over[:50])
    assert isinstance(whole, ToolResult) and len(whole.evidence) == 50  # the cap is whole
    # One result's bytes against the per-result bound and then the per-run bound.
    size = whole.bytes
    assert size > 0
    assert _code(await _members(over[:50], result_bytes=size - 1)) is R.BYTE_LIMIT
    reads = MemoryReads().with_rows("case_members", over[:50])
    guard = _guard(reads, result_bytes=size, run_bytes=2 * size)
    for _ in range(2):
        assert isinstance(await guard.call("query_payments", MEMBERS), ToolResult)
    held = dict(guard.registered)
    assert _code(await guard.call("query_payments", MEMBERS)) is R.BYTE_LIMIT
    assert dict(guard.registered) == held  # nothing partial, nothing more


_SCOPE_FIELDS = {f.name for f in fields(QualificationScope) if f.init} - {"deadline", "seal"}


def test_guard_refuses_a_qualification_scope() -> None:
    b = binding()
    scope = QualificationScope(
        **{n: getattr(b, n) for n in _SCOPE_FIELDS}, deadline=b.dispatch_deadline, seal=SEAL
    )
    with pytest.raises(TypeError):
        ToolGuard(scope, MemoryReads(), ToolLimits())  # type: ignore[arg-type]


def test_runner_mapping_actor_revoked_failed_others_incomplete() -> None:
    assert len(AgentRefusal) == 18
    for code in AgentRefusal:
        failed = code is R.ACTOR_REVOKED
        state = InvestigationState.FAILED if failed else InvestigationState.INCOMPLETE
        assert ToolRefusal(code).closes == (state, code.value)


async def test_logs_carry_no_text(caplog: pytest.LogCaptureFixture) -> None:
    canary = "CANARY-7f3a"
    rows = [member_row(P_A, 118, supplier_name=f"{canary} Joinery"), member_row(P_B, 342)]
    reads = MemoryReads().with_rows("case_members", rows).with_rows("member_detail", rows)
    reads.rows["get_case"] = [case_row(family="SAME_SUPPLIER")]
    guard = _guard(reads)
    with caplog.at_level(logging.DEBUG):
        assert isinstance(await guard.call("query_payments", MEMBERS), ToolResult)
        assert isinstance(await guard.call("query_payments", _detail("p1")), ToolResult)
        await guard.call("query_payments", json.dumps({"template": canary}))
        await guard.call(f"tool {canary}", "{}")
        await guard.call("get_case", "{}")
    records = [r for r in caplog.records if r.name == "spa.agent"]
    assert len(records) == 5  # one per decision
    for record in records:
        message = record.getMessage()
        keys = re.findall(r"(\w+)=", message)
        assert keys == [
            "run_id",
            "tool",
            "code",
            "rows",
            "bytes",
            "untrusted_records",
            "latency_ms",
        ]
        assert f"run_id={RUN}" in message
    text = caplog.text
    for secret in (canary, str(P_A), str(P_B), "ev1:", "p1", "t1", "Joinery", "2026-11"):
        assert secret not in text, secret
    assert date(2026, 11, 3).isoformat() not in text


async def test_screening_is_checked_but_left_for_the_runner_to_admit() -> None:
    # The guard only checks that the run's names could be screened; every request screens
    # its slots again, so the runner admits each screen_untrusted call itself, once.
    names = [f"Supplier {i}" for i in range(3)]
    rows = [member_row(uuid4(), i, supplier_name=n) for i, n in enumerate(names)]
    guard = _guard(MemoryReads().with_rows("case_members", rows))
    assert isinstance(await guard.call("query_payments", MEMBERS), ToolResult)
    assert not hasattr(guard, "admission")
    runner = ScreeningAdmission()
    plan = screening_plan("", names)
    assert [runner.admit(plan) for _ in range(4)] == [True, True, True, False]  # 3 calls
    # Names across calls are checked together: 6,000 then 4,001 UTF-16 units refuse.
    first = [member_row(P_A, 1, supplier_name="a" * 6_000)]
    second = [member_row(P_B, 2, supplier_name="b" * 4_001)]
    reads = MemoryReads().with_rows("case_members", first).with_rows("list_case_flags", [])
    split = _guard(reads.with_rows("member_detail", second))
    assert isinstance(await split.call("query_payments", MEMBERS), ToolResult)
    split._payments["p9"] = P_B  # a second member reached by ref
    assert _code(await split.call("query_payments", _detail("p9"))) is R.UNTRUSTED_LIMIT


async def test_failures_inside_a_call_are_tool_failed_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(MemoryReads):
        async def read(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("driver gone")

    with caplog.at_level(logging.INFO, logger="spa.agent"):
        assert _code(await _guard(Broken()).call("get_case", "{}")) is R.TOOL_FAILED
        floats = [member_row(P_A, 1, gross=1250.0)]  # not a Decimal: no sealed form
        assert _code(await _members(floats)) is R.TOOL_FAILED
        lone = '{"template":"case_members","x":"\ud800"}'  # a lone surrogate
        assert _code(await _guard().call("query_payments", lone)) is R.ARGS_INVALID
    codes = re.findall(r"code=(\w+)", caplog.text)
    assert codes == ["tool_failed", "tool_failed", "args_invalid"]
    assert "driver gone" not in caplog.text


async def test_calls_on_one_run_are_serialized() -> None:
    reads = MemoryReads(delay=0.05)
    guard = _guard(reads)
    results = await asyncio.gather(*(guard.call("get_case", "{}") for _ in range(3)))
    assert all(isinstance(r, ToolResult) for r in results)
    assert reads.most_at_once == 1  # one connection per worker: never two reads at once


def test_bindings_are_built_only_by_the_binding_code() -> None:
    values = {f.name: getattr(binding(), f.name) for f in fields(RunBinding) if f.init}
    values.pop("seal")
    with pytest.raises(TypeError):
        RunBinding(**values)
    with pytest.raises(TypeError):
        QualificationScope(
            **{n: values[n] for n in _SCOPE_FIELDS}, deadline=values["dispatch_deadline"]
        )
