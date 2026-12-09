"""The attended nonterminal-age check: its verdict, its evidence and its failures."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from scripts.window import outbox_age
from scripts.window.outbox_age import Age, UnboundError, verdict

EPOCH = UUID("11111111-1111-4111-8111-111111111111")
AT = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
CLEAN = Age(EPOCH, tenants=3, live=2, overdue=0, oldest_seconds=120, checked_at=AT)


def test_aggregates_only_in_the_completion_line() -> None:
    line = outbox_age.line(CLEAN, "ok", "kept")
    assert line == (
        f"outbox-age: result=ok epoch={EPOCH} coverage=kept tenants=3 live=2 overdue=0 "
        "oldest_age_s=120 checked_at=2026-12-14T15:00:00Z"
    )


def test_an_empty_outbox_has_no_oldest_age() -> None:
    empty = Age(EPOCH, tenants=3, live=0, overdue=0, oldest_seconds=None, checked_at=AT)
    assert "oldest_age_s=none" in outbox_age.line(empty, "ok", "first")


@pytest.mark.parametrize(
    ("age", "previous", "expected"),
    [
        (CLEAN, None, ("ok", "first")),  # the window's first check
        (CLEAN, AT - timedelta(minutes=15), ("ok", "kept")),  # exactly the limit
        (CLEAN, AT - timedelta(minutes=15, seconds=1), ("unknown", "gap")),  # late
        (CLEAN, AT + timedelta(seconds=1), ("unknown", "out-of-order")),
        (Age(EPOCH, 3, 2, 1, 2701, AT), AT - timedelta(minutes=5), ("overdue", "kept")),
        (Age(EPOCH, 3, 2, 1, 2701, AT), AT - timedelta(hours=1), ("overdue", "gap")),
    ],
)
def test_the_verdict_keeps_45_minutes_and_a_15_minute_coverage_interval(
    age: Age, previous: datetime | None, expected: tuple[str, str]
) -> None:
    assert verdict(age, previous) == expected


def _main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Age | BaseException,
    previous: Any = None,
) -> int:
    async def run(epoch: UUID) -> Age:
        assert epoch == EPOCH
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(outbox_age, "_run", run)
    args = ["--epoch", str(EPOCH), "--evidence", str(tmp_path / "evidence.json")]
    if previous is not None:
        (tmp_path / "previous.json").write_text(
            previous if isinstance(previous, str) else json.dumps(previous), encoding="utf-8"
        )
        args += ["--previous", str(tmp_path / "previous.json")]
    return outbox_age.main(args)


def test_a_completed_check_prints_one_line_and_leaves_its_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    previous = {"epoch": str(EPOCH), "checked_at": "2026-12-14T14:50:00Z"}
    assert _main(tmp_path, monkeypatch, CLEAN, previous) == 0
    assert capsys.readouterr().out.strip().endswith("checked_at=2026-12-14T15:00:00Z")
    evidence = json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8"))
    assert evidence == {
        "epoch": str(EPOCH),
        "checked_at": "2026-12-14T15:00:00Z",
        "result": "ok",
        "coverage": "kept",
        "tenants": 3,
        "live": 2,
        "overdue": 0,
        "oldest_age_s": 120,
    }


def test_an_overdue_row_exits_1_and_a_gap_exits_3_both_with_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(tmp_path, monkeypatch, Age(EPOCH, 3, 2, 1, 3000, AT)) == 1
    assert (tmp_path / "evidence.json").exists()
    late = {"epoch": str(EPOCH), "checked_at": "2026-12-14T14:30:00Z"}
    assert _main(tmp_path, monkeypatch, CLEAN, late) == 3
    assert json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8"))["coverage"] == "gap"


@pytest.mark.parametrize(
    "previous",
    [
        {"epoch": "22222222-2222-4222-8222-222222222222", "checked_at": "2026-12-14T14:55:00Z"},
        {"epoch": str(EPOCH)},
        {"epoch": str(EPOCH), "checked_at": "yesterday"},
        "not json",
    ],
)
def test_unusable_previous_evidence_is_unknown_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: Any
) -> None:
    assert _main(tmp_path, monkeypatch, CLEAN, previous) == 3
    evidence = json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8"))
    assert (evidence["result"], evidence["coverage"]) == ("unknown", "unreadable-previous")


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
