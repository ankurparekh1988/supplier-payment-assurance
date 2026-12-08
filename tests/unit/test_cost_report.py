"""The C14 cost report's arithmetic and the conditions that need the owner."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from scripts.cost.c14 import CostRow, Report, rows_from_query, summarize

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
APP = "/subscriptions/s/resourcegroups/rg-spa-dev-uks/providers/microsoft.app/jobs/caj-spa-worker"
STATE = (
    "/subscriptions/s/resourcegroups/rg-spa-bootstrap-uks/providers/microsoft.storage/"
    "storageaccounts/st"
)


def _row(
    resource: str, day: int, cost: float, meter: str = "Standard Storage", quantity: float = 0.0
) -> CostRow:
    group = resource.split("/")[4]
    return CostRow(resource, group, meter, date(2026, 12, day), cost, quantity)


def _summary(
    rows: list[CostRow],
    resources: list[dict[str, Any]] | None = None,
    proof_expiries: dict[str, datetime] | None = None,
) -> Report:
    return summarize(
        rows,
        window_group="rg-spa-dev-uks",
        resources=resources or [],
        proof_expiries=proof_expiries or {},
        now=NOW,
    )


def test_query_rows_are_read_by_column_name() -> None:
    columns = [
        {"name": n}
        for n in (
            "Cost",
            "UsageQuantity",
            "UsageDate",
            "ResourceId",
            "ResourceGroupName",
            "Meter",
            "Currency",
        )
    ]
    [row] = rows_from_query(
        columns,
        [[1.5, 3600, 20261227, APP.upper(), "RG-SPA-DEV-UKS", "Standard vCPU Active Usage", "CAD"]],
    )
    assert row == CostRow(
        APP, "rg-spa-dev-uks", "Standard vCPU Active Usage", date(2026, 12, 27), 1.5, 3600.0
    )


def test_cost_is_totalled_by_resource_and_meter_deleted_ones_included() -> None:
    report = _summary([_row(APP, 27, 1.0), _row(APP, 27, 0.5), _row(STATE, 27, 0.25)])
    assert round(report.total, 2) == 1.75
    assert report.by_resource[APP] == {"Standard Storage": 1.5}
    assert report.problems == []


def test_window_days_count_only_billed_days_in_the_window_group() -> None:
    rows = [_row(APP, day, 0.1) for day in range(1, 12)] + [_row(STATE, 5, 9.0), _row(APP, 13, 0.0)]
    report = _summary([*rows, _row(APP, 27, 0.1)])
    assert report.window_days == 12
    assert any("billed window days" in p for p in report.problems)


def test_replica_seconds_come_from_the_vcpu_meter_and_stop_at_80_percent() -> None:
    under = _summary([_row(APP, 27, 0.0, "Standard vCPU Active Usage", 159_999.0)])
    at = _summary([_row(APP, 27, 0.0, "Standard vCPU Active Usage", 160_000.0)])
    assert under.replica_seconds == 639_996.0 and under.problems == []
    assert any("stop line" in p for p in at.problems)


def test_stale_or_missing_cost_data_needs_the_owner() -> None:
    assert any("stale or missing" in p for p in _summary([]).problems)
    assert any("stale" in p for p in _summary([_row(APP, 25, 0.1)]).problems)


def test_a_resource_past_its_expiry_needs_the_owner() -> None:
    resources = [
        {"id": APP, "tags": {"expires_at": "2026-12-28T08:00:00Z"}},
        {"id": STATE, "tags": {}},
    ]
    report = _summary([_row(APP, 27, 0.1)], resources=resources)
    assert report.past_expiry == [APP]


def test_checkpoints_get_notices_seven_days_and_one_day_before_expiry() -> None:
    expiries = {
        "a": NOW + timedelta(days=6),
        "b": NOW + timedelta(hours=20),
        "c": NOW + timedelta(days=20),
    }
    report = _summary([_row(APP, 27, 0.1)], proof_expiries=expiries)
    assert [n.split()[3] for n in report.notices] == ["b", "a"]
    assert "within 1 day" in report.notices[0] and "within 7 day" in report.notices[1]
