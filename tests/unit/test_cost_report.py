"""The C14 cost report: the query it sends, its arithmetic, and what needs the owner."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from scripts.cost.c14 import (
    CostRow,
    Execution,
    QueryError,
    Report,
    billed_days,
    days_over_limit,
    fetch_rows,
    merge_ledger,
    overdue_checkpoints,
    query_body,
    replica_seconds,
    rows_from_query,
    summarize,
    window_intervals,
)

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
WINDOW, BOOT = "rg-spa-dev-uks", "rg-spa-bootstrap-uks"
APP = f"/subscriptions/s/resourcegroups/{WINDOW}/providers/microsoft.app/jobs/caj-spa-worker"
ENV = f"/subscriptions/s/resourcegroups/{WINDOW}/providers/microsoft.app/managedenvironments/cae"
STATE = f"/subscriptions/s/resourcegroups/{BOOT}/providers/microsoft.storage/storageaccounts/st"
OTHER = "/subscriptions/s/resourcegroups/rg-other/providers/microsoft.web/sites/x"
COLUMNS = [
    {"name": n} for n in ("Cost", "UsageQuantity", "UsageDate", "ResourceId", "Meter", "Currency")
]


def _row(
    resource: str, day: int, cost: float | None, meter: str = "Storage", qty: float = 0.0
) -> CostRow:
    return CostRow(resource, meter, date(2026, 12, day), cost, qty, "CAD")


def _summary(rows: list[CostRow], **kwargs: Any) -> Report:
    defaults: dict[str, Any] = {
        "project_groups": (WINDOW, BOOT),
        "resources": [],
        "proof_expiries": {},
        "used_seconds": 0.0,
        "window_days": 0,
        "now": NOW,
    }
    return summarize(rows, **(defaults | kwargs))


def test_the_query_groups_by_at_most_two_dimensions_and_filters_nothing() -> None:
    body = query_body(date(2026, 12, 28))
    assert [g["name"] for g in body["dataset"]["grouping"]] == ["ResourceId", "Meter"]
    assert "filter" not in body["dataset"]  # deleted and untagged resources are still reported
    assert body["timePeriod"]["from"] == "2026-12-01T00:00:00Z"


def test_every_page_is_read_with_the_same_query() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    pages = {
        "/first": {
            "properties": {
                "columns": COLUMNS,
                "rows": [[1, 0, 20261201, APP, "m", "CAD"]],
                "nextLink": "/second",
            }
        },
        "/second": {
            "properties": {
                "columns": COLUMNS,
                "rows": [[2, 0, 20261202, APP, "m", "CAD"]],
                "nextLink": None,
            }
        },
    }

    def post(url: str, body: dict[str, Any]) -> dict[str, Any]:
        sent.append((url, body))
        return pages[url]

    rows = fetch_rows(post, "/first", {"q": 1})
    assert [r.cost for r in rows] == [1.0, 2.0]
    assert sent == [("/first", {"q": 1}), ("/second", {"q": 1})]


def test_rows_are_read_by_column_name_and_a_missing_value_stays_unknown() -> None:
    [row] = rows_from_query(COLUMNS, [[None, 3600, 20261227, APP.upper(), "vCPU", "CAD"]])
    assert row == CostRow(APP, "vCPU", date(2026, 12, 27), None, 3600.0, "CAD")
    assert row.resource_group == WINDOW


def test_a_missing_column_refuses_the_whole_query() -> None:
    with pytest.raises(QueryError):
        rows_from_query(COLUMNS[:-1], [])


def test_cost_is_totalled_by_resource_and_meter_deleted_ones_included() -> None:
    report = _summary([_row(APP, 27, 1.0), _row(APP, 27, 0.5), _row(STATE, 27, 0.25)])
    assert report.total == pytest.approx(1.75)
    assert report.by_resource[APP] == {"Storage": 1.5}
    assert report.problems == []


def test_spend_outside_the_project_groups_is_reported_as_unattributed() -> None:
    report = _summary([_row(APP, 27, 1.0), _row(OTHER, 27, 0.4), _row("", 27, 0.1)])
    assert report.unattributed == pytest.approx(0.5)
    assert report.total == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("rows", "needle"),
    [
        ([_row(APP, 27, None)], "unknown cost"),
        (
            [_row(APP, 27, 1.0), CostRow(STATE, "m", date(2026, 12, 27), 1.0, 0.0, "USD")],
            "currencies",
        ),
        ([_row(APP, 20, 1.0)], "stale"),
        ([], "stale"),
    ],
)
def test_unknown_or_inconsistent_data_needs_the_owner(rows: list[CostRow], needle: str) -> None:
    report = _summary(rows)
    assert any(needle in p for p in report.problems)
    assert not report.may_open


def test_a_positive_management_meter_stops_new_windows_even_at_zero_cost() -> None:
    report = _summary([_row(APP, 27, 1.0), _row(ENV, 27, 0.0, "Environment Management Hour", 3.0)])
    assert any("management" in p for p in report.problems)
    assert not report.may_open


def test_replica_seconds_come_from_executions_and_the_api_replicas_metric() -> None:
    start = NOW - timedelta(hours=1)
    executions = [
        Execution("maintenance", "m-1", start, start + timedelta(seconds=40)),
        Execution("worker", "w-1", start, None),  # still running: counted to now
    ]
    points: list[dict[str, Any]] = [
        {"maximum": 1},
        {"maximum": 0},
        {"maximum": None},
        {"maximum": 1},
    ]
    assert replica_seconds(executions, points, NOW) == 40 + 3600 + 2 * 60


def test_the_ledger_keeps_executions_the_platform_no_longer_lists() -> None:
    start = NOW - timedelta(days=2)
    old = [Execution("maintenance", "m-1", start, start + timedelta(seconds=30))]
    fresh = [Execution("maintenance", "m-2", NOW - timedelta(hours=1), NOW)]
    merged, gaps = merge_ledger(old, fresh, listed_cap=100)
    assert {e.name for e in merged} == {"m-1", "m-2"} and gaps == []


def test_a_full_listing_newer_than_the_ledger_is_a_gap() -> None:
    old = [Execution("maintenance", "m-0", NOW - timedelta(days=3), NOW - timedelta(days=3))]
    fresh = [
        Execution("maintenance", f"m-{i}", NOW - timedelta(minutes=i), NOW - timedelta(minutes=i))
        for i in range(1, 101)
    ]
    _, gaps = merge_ledger(old, fresh, listed_cap=100)
    assert gaps == ["maintenance"]


def test_the_stop_line_stops_triggers_and_ingress() -> None:
    report = _summary([_row(APP, 27, 1.0)], used_seconds=640_000.0)
    assert report.stop and not report.may_open


def test_window_days_are_counted_from_every_window_this_month() -> None:
    manifests = [
        {"epoch": "a", "stage": "base", "applied_at": "2026-12-02T10:00:00Z"},
        {"epoch": "a", "stage": "destroy", "applied_at": "2026-12-04T01:00:00Z"},
        {"epoch": "b", "stage": "base", "applied_at": "2026-12-27T10:00:00Z"},
    ]
    intervals = window_intervals(manifests, live_epochs={"b"}, now=NOW)
    assert billed_days(intervals, date(2026, 12, 1)) == 3 + 2


def test_a_window_that_ended_without_a_record_is_unknown() -> None:
    manifests = [{"epoch": "a", "stage": "base", "applied_at": "2026-12-02T10:00:00Z"}]
    with pytest.raises(QueryError):
        window_intervals(manifests, live_epochs=set(), now=NOW)


def test_opening_must_fit_the_days_in_every_month() -> None:
    rows = [_row(APP, 27, 1.0)]
    assert _summary(rows, window_days=10).may_open
    assert not _summary(rows, window_days=11).may_open
    over = _summary(rows, over_limit=["2027-01: 12 billed window days with this window, over 10"])
    assert not over.may_open and over.problems == [
        "2027-01: 12 billed window days with this window, over 10"
    ]


def test_resources_past_expiry_and_checkpoint_notices() -> None:
    resources = [
        {"id": APP, "tags": {"expires_at": "2026-12-27T00:00:00Z"}},
        {"id": STATE, "tags": {}},
    ]
    report = _summary(
        [_row(APP, 27, 1.0)], resources=resources, proof_expiries={"e": NOW + timedelta(hours=12)}
    )
    assert report.past_expiry == [APP]
    assert report.notices and "1 day" in report.notices[0]


def test_checkpoints_past_retention_are_overdue_after_the_lifecycle_grace() -> None:
    def blob(name: str, age_days: int, version: str | None = None) -> dict[str, Any]:
        created = (NOW - timedelta(days=age_days)).isoformat()
        return {"name": name, "versionId": version, "properties": {"creationTime": created}}

    blobs = [
        blob("e1/g1.dump", 38),
        blob("e1/g1.dump", 38, "v1"),
        blob("e2/g2.dump", 36),  # within the lifecycle's grace
        blob("stray.bin", 0),
    ]
    overdue = overdue_checkpoints(blobs, NOW)
    assert overdue == [
        "e1/g1.dump (current)",
        "e1/g1.dump (version v1)",
        "stray.bin (not a checkpoint)",
    ]


def test_early_in_a_month_the_query_reaches_back_for_freshness() -> None:
    body = query_body(date(2026, 12, 1))
    assert body["timePeriod"]["from"] == "2026-11-28T00:00:00Z"


def test_last_months_rows_show_freshness_but_not_this_months_cost() -> None:
    first = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    row = CostRow(APP, "Storage", date(2026, 11, 30), 2.0, 0.0, "CAD")
    report = _summary([row], now=first)
    assert report.total == 0.0 and report.latest_usage == date(2026, 11, 30)
    assert report.problems == []


def test_a_gated_window_is_checked_in_every_month_it_touches() -> None:
    # Nine January days already planned elsewhere; a window from 30 December adds 1-3 January.
    used = {"a": (datetime(2027, 1, 10, tzinfo=UTC), datetime(2027, 1, 18, 23, tzinfo=UTC))}
    late = datetime(2026, 12, 30, 9, tzinfo=UTC)
    over = days_over_limit(used, late, datetime(2027, 1, 3, 9, tzinfo=UTC))
    assert over == ["2027-01: 12 billed window days with this window, over 10"]
    assert days_over_limit(used, late, datetime(2027, 1, 1, 9, tzinfo=UTC)) == []
