"""The paired stop, the selftest's own stop, reviewed budget files and switch audits."""

from collections.abc import Sequence

import pytest
import yaml

from spa.app.ai import TokenUsage
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import OwnerOps
from spa.domain.ledger import Month, Reservation, ResState
from spa.ledger import CommittedFileError, budget_file, reviewed_revision
from tests.unit.ledger.support import BUDGET, OWNER, World, budget, embed, opened


def month(world: World, key: str = "2026-12") -> Month:
    return Month.from_doc(world.docs()[f"month:{key}"])


def switch_audits(world: World, key: str) -> list[tuple[str, object]]:
    found = [
        (d["action"], d["detail"].get("seq"))
        for k, d in world.docs().items()
        if k.startswith("audit:") and d["month"] == key
    ]
    return [(action, seq) for action, seq in found if seq is not None]


async def test_a_lost_response_never_splits_the_kill_switch() -> None:
    world = await opened()
    await world.owner().open_month(budget(month="2027-01"))
    await world.snapshotter().run()
    await world.owner().enable("2027-01")
    world.store.fail_after_commit = True
    await world.owner().disable()
    assert (month(world).enabled, month(world, "2027-01").enabled) == (False, False)
    for key in ("2026-12", "2027-01"):
        seqs = [seq for action, seq in switch_audits(world, key) if action == "disable"]
        assert seqs == [month(world, key).switch_seq]  # one audit each, no retry duplicate


async def test_selftest_never_reverses_an_owner_stop_made_meanwhile() -> None:
    world = await opened()
    ledger = world.ledger(OWNER)
    owner = OwnerOps(ledger, owner=OWNER)
    reserve = ledger.reserve
    calls = 0

    async def reserve_while_owner_stops(attempt: object) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:  # after the selftest's own stop, the owner pulls the kill switch
            await world.owner().disable()
        return await reserve(attempt)  # type: ignore[arg-type]

    ledger.reserve = reserve_while_owner_stops  # type: ignore[method-assign]
    report = await owner.selftest("2026-12")
    assert report["restored"] == "left disabled: stop_changed"
    assert (month(world).enabled, month(world).disabled_reason) == (False, "kill_switch")
    assert report["result"] == "ok"


async def test_selftest_refuses_another_month_before_any_write() -> None:
    world = await opened()
    await world.owner().open_month(budget(month="2027-01"))
    await world.snapshotter().run()
    await world.owner().enable("2027-01")
    before = world.docs()
    with pytest.raises(Refused, match="month"):
        await world.owner().selftest("2027-01")
    assert world.docs() == before


async def test_a_failed_selftest_check_cleans_up_and_reports_failed() -> None:
    world = await opened()
    owner = world.owner()

    async def no_stop(keys: list[str], reason: str, now: object, **_: object) -> dict[str, int]:
        return {k: month(world, k).switch_seq for k in keys}  # the stop silently fails

    owner._stop = no_stop  # type: ignore[method-assign]
    report = await owner.selftest("2026-12")
    assert (report["disabled_refuses"], report["result"]) == ("FAILED", "FAILED")
    held = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    assert {r.state for r in held} == {ResState.RELEASED}  # nothing left reserved


def _git(files: dict[str, dict[str, object]], heads: list[str]) -> tuple[list[list[str]], object]:
    calls: list[list[str]] = []
    blobs = {f"blob-{path}": data for path, data in files.items()}

    def run(arguments: Sequence[str]) -> str:
        calls.append(list(arguments))
        if arguments[:2] == ["rev-parse", "--verify"] and arguments[2] == "origin/main^{commit}":
            return heads.pop(0) + "\n"  # origin/main moves after the first read
        if arguments[0] == "rev-parse":
            revision, _, path = arguments[2].partition(":")
            if revision != "c1" or path not in files:
                raise CommittedFileError("not committed on origin/main")
            return f"blob-{path}\n"
        if arguments[:2] == ["cat-file", "blob"]:
            return str(yaml.safe_dump(blobs[arguments[2]]))
        raise AssertionError(arguments)

    return calls, run


def test_one_revision_and_its_exact_blobs_are_read_for_the_whole_chain() -> None:
    files: dict[str, dict[str, object]] = {
        "ops/budget/2026-12.yaml": dict(BUDGET),
        "ops/budget/2026-12-topup-1.yaml": {
            "month": "2026-12",
            "topup": 1,
            "predecessor": "blob-ops/budget/2026-12.yaml",
            "cap_total_usd": "3.00",
            "allocations_usd": {"dev": "3.00"},
        },
    }
    calls, run = _git(files, ["c1", "c2"])
    revision = reviewed_revision(run)  # type: ignore[arg-type]
    chain = [budget_file("2026-12", n, revision, run) for n in (0, 1)]  # type: ignore[arg-type]
    assert [f.blob for f in chain] == [f"blob-{p}" for p in files]
    assert [c for c in calls if "origin/main^{commit}" in c[-1]] == [
        ["rev-parse", "--verify", "origin/main^{commit}"]
    ]
    path_reads = [c for c in calls if c[0] == "rev-parse" and c[2] != "origin/main^{commit}"]
    assert len(path_reads) == 2 and all(c[2].startswith("c1:") for c in path_reads)


@pytest.mark.parametrize(
    ("asked", "content"),
    [
        (("2026-12", 0), {**BUDGET, "month": "2026-11"}),
        (("2026-12", 1), {**BUDGET, "topup": 2, "predecessor": "x"}),
    ],
    ids=["another_month", "another_topup"],
)
def test_a_file_that_is_not_the_one_asked_for_is_refused(
    asked: tuple[str, int], content: dict[str, object]
) -> None:
    name = "2026-12.yaml" if asked[1] == 0 else "2026-12-topup-1.yaml"
    _, run = _git({f"ops/budget/{name}": content}, ["c1"])
    revision = reviewed_revision(run)  # type: ignore[arg-type]
    with pytest.raises(CommittedFileError):
        budget_file(*asked, revision, run)  # type: ignore[arg-type]


async def test_an_overrun_stop_is_an_audited_switch_and_cannot_be_flipped_back() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(6))  # overrun
    stopped = month(world)
    assert ("disable", stopped.switch_seq) in switch_audits(world, "2026-12")
    assert (await world.snapshotter().run()).status == "OK"
    world.store.tamper("month:2026-12", enabled=True, disabled_reason=None)
    verdict = await world.snapshotter().run()
    assert "switch:month:2026-12" in verdict.reasons


async def test_an_owner_stop_before_the_selftest_stop_is_never_replaced() -> None:
    world = await opened()
    ledger = world.ledger(OWNER)
    owner = OwnerOps(ledger, owner=OWNER)
    release = ledger.release

    async def release_then_owner_stops(res_id: str) -> None:
        await release(res_id)
        await world.owner().disable()  # between the selftest's release and its own stop

    ledger.release = release_then_owner_stops  # type: ignore[method-assign]
    report = await owner.selftest("2026-12")
    assert (month(world).enabled, month(world).disabled_reason) == (False, "kill_switch")
    assert report["restored"] == "left disabled: stop_changed"
    assert [a for a, _ in switch_audits(world, "2026-12")].count("disable") == 1
