"""The attended nonterminal-age check: its verdict, its evidence and its failures."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from scripts.window import outbox_age
from scripts.window.outbox_age import Age, Observation, UnboundError, read_evidence, verdict

EPOCH = UUID("11111111-1111-4111-8111-111111111111")
AT = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
CLEAN = Age(EPOCH, 3, 2, 0, 120, started_at=AT - timedelta(seconds=1), checked_at=AT)
SINCE = AT - timedelta(minutes=10)  # this active period began then


def _at(minutes: float) -> datetime:
    return AT + timedelta(minutes=minutes)


def _seen(started: float, checked: float | None = None) -> Observation:
    """A previous check, its observations from ``started`` to ``checked`` minutes from AT."""
    return Observation(_at(started), _at(started if checked is None else checked))


def _late(oldest: int, overdue: int = 0) -> Age:
    return Age(EPOCH, 3, 2, overdue, oldest, started_at=AT, checked_at=AT)


def test_aggregates_only_in_the_completion_line() -> None:
    line = outbox_age.line(CLEAN, "ok", "kept", SINCE)
    assert line == (
        f"outbox-age: result=ok epoch={EPOCH} coverage=kept tenants=3 live=2 overdue=0 "
        "oldest_age_s=120 active_since=2026-12-14T14:50:00Z "
        "started_at=2026-12-14T14:59:59Z checked_at=2026-12-14T15:00:00Z"
    )


def test_an_empty_outbox_has_no_oldest_age() -> None:
    empty = Age(EPOCH, 3, 0, 0, None, started_at=AT, checked_at=AT)
    shown = outbox_age.line(empty, "qualified", "inactive", None)
    assert "oldest_age_s=none" in shown and "active_since=none" in shown


@pytest.mark.parametrize(
    ("previous", "since", "expected"),
    [
        # The first check of an active period counts only within 15 minutes of activation.
        (None, SINCE, ("ok", "first")),
        (None, _at(-15), ("ok", "first")),
        (None, _at(-15) - timedelta(seconds=1), ("unknown", "missing-previous")),
        # Evidence from before this activation (an earlier period, or the pre-activation
        # qualification) doesn't cover it: the same 15 minutes from activation apply.
        (_seen(-40), _at(-5), ("ok", "first")),
        (_seen(-40), _at(-30), ("unknown", "missing-previous")),
        # Within the period, the interval runs from the previous check's first observation.
        (_seen(-15), _at(-20), ("ok", "kept")),
        (_seen(-15, -14), _at(-20), ("ok", "kept")),
        (Observation(_at(-15) - timedelta(seconds=1), _at(-14)), _at(-20), ("unknown", "gap")),
        (_seen(1), _at(-20), ("unknown", "out-of-order")),  # a previous check after this one
        (None, _at(1), ("unknown", "out-of-order")),  # activated after this observation
        # No active window: the pre-activation qualification, whatever came before.
        (_seen(-600), None, ("qualified", "inactive")),
    ],
)
def test_coverage_runs_from_activation_and_between_actual_observations(
    previous: Observation | None, since: datetime | None, expected: tuple[str, str]
) -> None:
    assert verdict(CLEAN, previous, since) == expected


@pytest.mark.parametrize(
    ("age", "previous", "since", "expected"),
    [
        (_late(3000, overdue=1), _seen(-5), _at(-20), ("overdue", "kept")),
        (_late(3000, overdue=1), _seen(-60), _at(-90), ("overdue", "gap")),
        # The count is taken tenant by tenant; the oldest age at the end of the read. A row
        # that crossed 45 minutes in between is overdue, never healthy.
        (_late(2701), _seen(-5), _at(-20), ("overdue", "kept")),
        (_late(2700), _seen(-5), _at(-20), ("ok", "kept")),  # the sweep's rule: more than 45
        (_late(2701), None, None, ("overdue", "inactive")),
    ],
)
def test_overdue_wins_and_the_final_oldest_age_counts(
    age: Age, previous: Observation | None, since: datetime | None, expected: tuple[str, str]
) -> None:
    assert verdict(age, previous, since) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(2700.0, 2700), (2700.000001, 2701), (2699.4, 2700), (-3.0, 0)],
)
def test_ages_round_up_so_a_crossing_is_never_hidden(seconds: float, expected: int) -> None:
    assert outbox_age.seconds_since(AT - timedelta(seconds=seconds), AT) == expected


def _main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Age | BaseException,
    previous: Any = None,
    since: str | None = "2026-12-14T14:50:00Z",
) -> int:
    async def run(epoch: UUID) -> Age:
        assert epoch == EPOCH
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(outbox_age, "_run", run)
    args = ["--epoch", str(EPOCH), "--evidence", str(tmp_path / "evidence.json")]
    if since is not None:
        args += ["--active-since", since]
    if previous is not None:
        (tmp_path / "previous.json").write_text(
            previous if isinstance(previous, str) else json.dumps(previous), encoding="utf-8"
        )
        args += ["--previous", str(tmp_path / "previous.json")]
    return outbox_age.main(args)


def _evidence(tmp_path: Path) -> dict[str, Any]:
    return dict(json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8")))


def _prior(**changes: Any) -> dict[str, Any]:
    """A previous check's evidence, valid unless changed."""
    prior: dict[str, Any] = {
        "epoch": str(EPOCH),
        "active_since": "2026-12-14T14:40:00Z",
        "started_at": "2026-12-14T14:50:00Z",
        "checked_at": "2026-12-14T14:50:01Z",
        "result": "ok",
        "coverage": "kept",
        "tenants": 3,
        "live": 1,
        "overdue": 0,
        "oldest_age_s": 30,
    }
    prior.update(changes)
    return prior


def test_a_completed_check_prints_one_line_and_leaves_its_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, _prior()) == 0
    assert capsys.readouterr().out.strip().endswith("checked_at=2026-12-14T15:00:00Z")
    assert _evidence(tmp_path) == {
        "epoch": str(EPOCH),
        "active_since": "2026-12-14T14:50:00Z",
        "started_at": "2026-12-14T14:59:59Z",
        "checked_at": "2026-12-14T15:00:00Z",
        "result": "ok",
        "coverage": "kept",
        "tenants": 3,
        "live": 2,
        "overdue": 0,
        "oldest_age_s": 120,
    }


def test_the_evidence_a_check_leaves_is_what_the_next_one_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, _prior()) == 0
    written = (tmp_path / "evidence.json").read_text(encoding="utf-8")
    assert read_evidence(written, EPOCH) == Observation(AT - timedelta(seconds=1), AT)


def test_an_overdue_row_exits_1_and_a_gap_exits_3_both_with_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(tmp_path, monkeypatch, _late(3000, overdue=1), _prior()) == 1
    assert _evidence(tmp_path)["result"] == "overdue"
    late = _prior(started_at="2026-12-14T14:30:00Z", checked_at="2026-12-14T14:30:00Z")
    assert _main(tmp_path, monkeypatch, CLEAN, late, since="2026-12-14T14:00:00Z") == 3
    assert _evidence(tmp_path)["coverage"] == "gap"


def test_missing_evidence_during_an_active_period_is_unknown_not_a_fresh_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, since="2026-12-14T14:30:00Z") == 3
    assert (_evidence(tmp_path)["result"], _evidence(tmp_path)["coverage"]) == (
        "unknown",
        "missing-previous",
    )


@pytest.mark.parametrize(
    "previous",
    [
        _prior(epoch="22222222-2222-4222-8222-222222222222"),
        {k: v for k, v in _prior().items() if k != "started_at"},
        _prior(extra=1),
        _prior(checked_at="yesterday"),
        _prior(started_at="2026-12-14T14:51:00Z"),  # starts after it ends
        _prior(result="ok", overdue=1, oldest_age_s=2800),  # overdue, recorded as ok
        _prior(result="ok", oldest_age_s=2701),  # past 45 minutes, recorded as ok
        _prior(result="ok", coverage="gap"),  # a gap recorded as ok
        _prior(result="overdue", overdue=1, oldest_age_s=60),  # overdue but young
        _prior(overdue=2),  # more overdue than live
        _prior(live=0),  # no live row, yet an oldest age
        _prior(oldest_age_s=None),  # live rows, no oldest age
        _prior(tenants=True),
        _prior(coverage="fine"),
        _prior(active_since=None),  # an active check without its activation time
        "not json",
        "[]",
    ],
)
def test_unusable_previous_evidence_is_unknown_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: Any
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, previous) == 3
    assert (_evidence(tmp_path)["result"], _evidence(tmp_path)["coverage"]) == (
        "unknown",
        "unreadable-previous",
    )


def test_the_pre_activation_qualification_reads_without_judging_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, "not json", since=None) == 0
    assert capsys.readouterr().out.startswith(f"outbox-age: result=qualified epoch={EPOCH} ")
    evidence = _evidence(tmp_path)
    assert (evidence["result"], evidence["coverage"], evidence["active_since"]) == (
        "qualified",
        "inactive",
        None,
    )


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (UnboundError("the window is CLOSED, not OPEN in this epoch"), "window-not-open-in-epoch"),
        (TimeoutError(), "timeout"),
        (RuntimeError("password=hunter2 host=db.internal"), "error"),
    ],
)
def test_a_failed_check_is_unknown_without_its_text_or_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    reason: str,
) -> None:
    assert _main(tmp_path, monkeypatch, error) == 3
    shown = capsys.readouterr()
    assert shown.out.strip() == f"outbox-age: result=unknown reason={reason}"
    assert "hunter2" not in shown.out + shown.err and "CLOSED" not in shown.out + shown.err
    assert not (tmp_path / "evidence.json").exists()
