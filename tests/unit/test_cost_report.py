"""The C14 cost report: the query it sends, its arithmetic, and what needs the owner."""

import json
import subprocess
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from scripts.cost import c14
from scripts.cost.c14 import (
    AzError,
    CostRow,
    Execution,
    InventoryError,
    Ledger,
    QueryError,
    Report,
    billed_days,
    classify_az_error,
    days_over_limit,
    fetch_rows,
    merge_ledger,
    overdue_checkpoints,
    query_body,
    render,
    replica_seconds,
    retry_throttled,
    rows_from_query,
    summarize,
    update_usage,
    window_epochs,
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
    intervals, unknown = window_intervals(manifests, live_epochs={"b"}, now=NOW)
    assert unknown == []
    assert billed_days(intervals, date(2026, 12, 1)) == 3 + 2


def test_a_window_that_ended_without_a_record_is_unknown_and_others_still_count() -> None:
    manifests = [
        {"epoch": "a", "stage": "base", "applied_at": "2026-12-02T10:00:00Z"},
        {"epoch": "b", "stage": "base", "applied_at": "2026-12-05T10:00:00Z"},
        {"epoch": "b", "stage": "destroy", "applied_at": "2026-12-06T10:00:00Z"},
    ]
    intervals, unknown = window_intervals(manifests, live_epochs=set(), now=NOW)
    assert set(intervals) == {"b"} and len(unknown) == 1 and "a" in unknown[0]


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


def test_retention_runs_from_the_checkpoints_own_creation_not_its_upload() -> None:
    created = {"e1/g1": NOW - timedelta(days=35, hours=1), "e2/g2": NOW - timedelta(days=34)}

    def blob(name: str, version: str | None = None, deleted: bool = False) -> dict[str, Any]:
        # Uploaded a day after the dump: the upload time must not extend retention.
        upload = created[name.rsplit(".", 1)[0].removesuffix(".manifest")] + timedelta(days=1)
        return {"name": name, "versionId": version, "deleted": deleted,
                "properties": {"creationTime": upload.isoformat()}}  # fmt: skip

    blobs = [
        blob("e1/g1.dump"),
        blob("e1/g1.manifest.json", "v1"),
        blob("e1/g1.dump", deleted=True),  # soft-deleted: a day longer is allowed
        blob("e2/g2.dump"),
        {"name": "e3/g3.dump", "properties": {"creationTime": NOW.isoformat()}},  # no manifest
        {"name": "stray.bin", "properties": {"creationTime": NOW.isoformat()}},
    ]
    assert overdue_checkpoints(blobs, created | {"e3/g3": None}, NOW) == [
        "e1/g1.dump (current)",
        "e1/g1.manifest.json (version v1)",
        "e3/g3.dump (creation unknown)",
        "stray.bin (not a checkpoint)",
    ]


def test_a_window_counts_from_its_first_apply_attempt_even_across_midnight() -> None:
    records = [
        {
            "epoch": "a",
            "stage": "base",
            "kind": "apply-start",
            "started_at": "2026-12-02T23:50:00Z",
        },
        {"epoch": "a", "stage": "base", "applied_at": "2026-12-03T00:20:00Z"},
        {"epoch": "a", "stage": "destroy", "applied_at": "2026-12-04T01:00:00Z"},
    ]
    intervals, unknown = window_intervals(records, live_epochs=set(), now=NOW)
    assert unknown == []
    assert billed_days(intervals, date(2026, 12, 1)) == 3


def test_an_apply_attempt_with_no_window_and_no_destroy_is_unknown() -> None:
    records = [
        {"epoch": "a", "stage": "base", "kind": "apply-start", "started_at": "2026-12-02T10:00:00Z"}
    ]
    _, unknown = window_intervals(records, live_epochs=set(), now=NOW)
    assert unknown


def test_a_failed_apply_that_left_nothing_ends_its_interval() -> None:
    records = [
        {
            "epoch": "a",
            "stage": "base",
            "kind": "apply-start",
            "started_at": "2026-12-02T23:50:00Z",
        },
        {
            "epoch": "a",
            "stage": "base",
            "kind": "apply-ended-empty",
            "ended_at": "2026-12-03T00:05:00Z",
        },
    ]
    intervals, unknown = window_intervals(records, live_epochs=set(), now=NOW)
    assert unknown == [] and billed_days(intervals, date(2026, 12, 1)) == 2


def test_a_new_month_is_not_a_gap_when_the_listing_reaches_back_before_it() -> None:
    newest = MONTH_START + timedelta(hours=10)
    listing = [
        Execution(
            "maintenance",
            f"m-{i}",
            newest - timedelta(minutes=15 * i),
            newest - timedelta(minutes=15 * i),
        )
        for i in range(100)
    ]
    assert listing[-1].start < MONTH_START
    _, gaps = merge_ledger([], listing, since=MONTH_START)
    assert gaps == []
    _, gaps = merge_ledger([], listing[:41], since=MONTH_START)  # all within the month
    assert gaps == []
    _, gaps = merge_ledger([], [e for e in listing if e.start > MONTH_START] * 3, since=MONTH_START)
    assert gaps == ["maintenance"]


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


EPOCH = "019b0000-0000-7000-8000-00000000000e"
MONTH_START = datetime(2026, 12, 1, tzinfo=UTC)


def _listing(count: int, newest: datetime, job: str = "worker") -> list[Execution]:
    return [
        Execution(
            job,
            f"{job}-{newest:%H%M}-{i}",
            newest - timedelta(minutes=i),
            newest - timedelta(minutes=i),
        )
        for i in range(count)
    ]


def test_a_gap_stays_unknown_in_every_later_report() -> None:
    first = update_usage(
        Ledger.empty("2026-12"), _listing(5, NOW - timedelta(hours=3)), {}, {EPOCH}, NOW
    )
    gapped = update_usage(first, _listing(100, NOW - timedelta(minutes=1)), {}, {EPOCH}, NOW)
    assert gapped.unknown
    # A later listing that overlaps what was recorded doesn't make the missed executions known.
    later = update_usage(gapped, _listing(100, NOW), {}, {EPOCH}, NOW)
    assert later.unknown == gapped.unknown
    assert Ledger.from_json(later.to_json()).unknown == later.unknown


def test_an_incomplete_final_snapshot_never_marks_the_window_final() -> None:
    gapped = update_usage(
        Ledger.empty("2026-12"), _listing(100, NOW), {}, {EPOCH}, NOW, snapshot=True
    )
    assert EPOCH not in gapped.finals and gapped.unknown
    clean = update_usage(Ledger.empty("2026-12"), _listing(3, NOW), {}, {EPOCH}, NOW, snapshot=True)
    assert clean.finals == {EPOCH} and not clean.unknown


def test_missing_replica_samples_count_at_the_upper_bound_not_zero() -> None:
    created = NOW - timedelta(minutes=4)
    points: list[dict[str, Any]] = [
        {"timeStamp": (created + timedelta(minutes=m)).isoformat(), "maximum": value}
        for m, value in ((0, 0), (1, None))
    ]
    ledger = update_usage(Ledger.empty("2026-12"), [], {"app": (created, points)}, {EPOCH}, NOW)
    # Minutes 0-3: one known zero, three unsampled at one replica each.
    assert ledger.api == {f"{EPOCH}|app": 180.0} and not ledger.unknown


def test_an_impossible_metric_value_is_unknown() -> None:
    created = NOW - timedelta(minutes=2)
    points = [{"timeStamp": created.isoformat(), "maximum": -1}]
    ledger = update_usage(Ledger.empty("2026-12"), [], {"app": (created, points)}, {EPOCH}, NOW)
    assert ledger.unknown


def test_executions_count_only_within_the_month() -> None:
    late_november = Execution(
        "daily", "d-1", MONTH_START - timedelta(seconds=100), MONTH_START + timedelta(seconds=50)
    )
    assert replica_seconds([late_november], [], NOW, since=MONTH_START) == 50


@pytest.mark.parametrize(
    "row",
    [
        CostRow(ENV, "Environment Management Hour", date(2026, 12, 27), 0.0, None, "CAD"),
        CostRow(APP, "Storage", date(2026, 12, 27), 1.0, 0.0, ""),
    ],
    ids=["management quantity missing", "currency missing"],
)
def test_missing_required_values_are_unknown_not_zero(row: CostRow) -> None:
    report = _summary([_row(APP, 27, 1.0), row])
    assert not report.may_open and any("unknown" in p for p in report.problems)


SUBSCRIPTION = "a2c306c1-ab85-4ba3-9312-7dc8adee395a"


@pytest.mark.parametrize(
    ("stderr", "kind", "status"),
    [
        (
            'ERROR: Too Many Requests({"error":{"code":"429","message":"Too many requests"}})',
            "throttled",
            429,
        ),
        (
            'ERROR: Forbidden({"error":{"code":"AuthorizationFailed","message":"The client \'x\' '
            "with object id 'y' does not have authorization over scope "
            f"'/subscriptions/{SUBSCRIPTION}'\"}}}})",
            "forbidden",
            403,
        ),
        (
            'ERROR: Unauthorized({"error":{"code":"InvalidAuthenticationToken"}})',
            "unauthenticated",
            401,
        ),
        ("ERROR: AADSTS700016: Please run 'az login' to setup account.", "unauthenticated", None),
        (
            'ERROR: Bad Request({"error":{"code":"BadRequest","message":"Invalid query"}})',
            "rejected",
            400,
        ),
        (
            f"ERROR: Not Found(... SubscriptionNotFound /subscriptions/{SUBSCRIPTION})",
            "not-found",
            404,
        ),
        ("ERROR: Service Unavailable({})", "service-error", 503),
        (
            "ERROR: HTTPSConnectionPool: Max retries exceeded (connection timed out)",
            "network",
            None,
        ),
        ("ERROR: something new", "unclassified", None),
    ],
)
def test_az_failures_are_classified_from_their_error_text(
    stderr: str, kind: str, status: int | None
) -> None:
    assert classify_az_error(stderr) == (kind, status)


def _fake_az(failing: str, stderr: str, inventory: str = "[]") -> Any:
    """``subprocess.run`` for c14: ``failing`` (an az command word) fails with ``stderr``; the
    window group's inventory (``resource list --resource-group``) is ``inventory``."""

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[1] == failing:
            raise subprocess.CalledProcessError(1, args, output="", stderr=stderr)
        out = (
            inventory if args[1:3] == ["resource", "list"] and "--resource-group" in args else "[]"
        )
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    return run


def _main(tmp_path: Path) -> int:
    return c14.main(
        [
            "--subscription", SUBSCRIPTION, "--window-group", WINDOW, "--bootstrap-group", BOOT,
            "--data-account", "stdata", "--state-account", "ststate", "--out", str(tmp_path),
        ]
    )  # fmt: skip


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Throttling retries record their waits here instead of sleeping."""
    recorded: list[float] = []
    monkeypatch.setattr(time, "sleep", recorded.append)
    return recorded


THROTTLED = (
    f'ERROR: Too Many Requests({{"error":{{"code":"429","message":"retry later for '
    f'/subscriptions/{SUBSCRIPTION}/providers/Microsoft.CostManagement/query"}}}})'
)


def test_a_failed_cost_query_is_unknown_with_an_explicit_status_and_no_new_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    waits: list[float],
) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_az("rest", THROTTLED))
    assert _main(tmp_path) == 2
    assert waits == [30, 60, 90]  # retried, then still throttled: fails closed
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    # Unknown, not a decision: no stop value, never may-open; the resource list did succeed.
    assert status == {"failed": "throttled", "http_status": 429, "may_open": False, "live": False}
    assert not (tmp_path / "ledger.json").exists()  # the last valid ledger stays the newest
    report = (tmp_path / "cost-report.md").read_text(encoding="utf-8")
    assert "UNKNOWN" in report and "throttled" in report
    shown = capsys.readouterr()
    for text in (report, shown.out, shown.err):
        assert SUBSCRIPTION not in text and "CostManagement/query" not in text
        assert "Too many requests" not in text  # never the raw error text


def test_a_failed_resource_list_leaves_liveness_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_az("resource", "ERROR: Forbidden({})"))
    assert _main(tmp_path) == 2
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["failed"] == "forbidden" and status["live"] is None


def test_the_public_report_names_no_subscription_and_no_other_project() -> None:
    rows = [
        _row(APP, 27, 1.0),
        _row(OTHER, 27, 0.4),
        _row(OTHER, 27, 0.0, "Environment Management Hour", 2.0),
    ]
    resources = [{"id": APP, "tags": {"expires_at": "2026-12-27T00:00:00Z"}}]
    text = render(_summary(rows, resources=resources), NOW)
    assert "/subscriptions/" not in text and "rg-other" not in text and "sites/x" not in text
    assert f"{WINDOW}/microsoft.app/jobs/caj-spa-worker" in text
    assert "outside the project's groups" in text
    assert "0.40" in text  # other spend is one unattributed total, never itemised


@pytest.mark.parametrize(
    ("kwargs", "stop", "may_open"),
    [
        ({}, False, True),
        ({"unknowns": ["listing gap"]}, True, False),  # unknown usage: stop, attended
        ({"used_seconds": 640_000.0}, True, False),  # the 80% line
        ({"rows": [_row(APP, 20, 1.0)]}, False, False),  # stale cost data: no new window
        ({"window_days": 11}, False, False),
        (
            {"rows": [_row(APP, 27, 1.0), _row(ENV, 27, 0.0, "Environment Management Hour", 1.0)]},
            False,
            False,
        ),  # management meter: no new window, attended close (not an automatic stop)
    ],
)
def test_stop_and_open_follow_the_approved_policy(
    kwargs: dict[str, Any], stop: bool, may_open: bool
) -> None:
    rows = kwargs.pop("rows", [_row(APP, 27, 1.0)])
    report = _summary(rows, **kwargs)
    assert (report.stop, report.may_open) == (stop, may_open)


def _tagged(epoch: str = "e1", expires: str = "2026-12-31T00:00:00Z") -> dict[str, Any]:
    return {"id": APP, "tags": {"window_epoch": epoch, "expires_at": expires}}


def test_only_a_verified_empty_inventory_is_no_window() -> None:
    assert window_epochs([]) == set()
    assert window_epochs([_tagged(), _tagged() | {"id": ENV}]) == {"e1"}


@pytest.mark.parametrize(
    "inventory",
    [
        [{"id": APP, "tags": {}}],  # untagged
        [{"id": APP}],  # no tags at all
        [_tagged("e1"), _tagged("e2")],  # two windows
        [_tagged(), _tagged(expires="2027-01-01T00:00:00Z")],  # inconsistent expiry
        [_tagged(), {"id": ENV, "tags": {"window_epoch": "e1"}}],  # one resource untagged
    ],
)
def test_resources_without_one_windows_tags_are_refused_never_absent(inventory: Any) -> None:
    with pytest.raises(InventoryError) as raised:
        window_epochs(inventory)
    assert raised.value.kind == "untagged-inventory" and raised.value.live is True


@pytest.mark.parametrize("inventory", [None, {}, "x", [1], [{"tags": {}}], [{"id": 3}]])
def test_a_malformed_inventory_is_unknown(inventory: Any) -> None:
    with pytest.raises(InventoryError) as raised:
        window_epochs(inventory)
    assert raised.value.kind == "malformed-inventory" and raised.value.live is None


@pytest.mark.parametrize(
    ("inventory", "kind", "live"),
    [
        (json.dumps([{"id": APP, "tags": {}}]), "untagged-inventory", True),
        ("null", "malformed-inventory", None),
    ],
)
def test_an_inventory_that_cant_establish_liveness_fails_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: str, kind: str, live: bool | None
) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_az("rest", THROTTLED, inventory))
    assert _main(tmp_path) == 2
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status == {"failed": kind, "http_status": None, "may_open": False, "live": live}
    assert not (tmp_path / "ledger.json").exists()


def test_a_failed_report_leaves_no_ledger_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ledger.json").write_text("{}", encoding="utf-8")  # left by an earlier step
    monkeypatch.setattr(subprocess, "run", _fake_az("rest", THROTTLED))
    assert _main(tmp_path) == 2
    assert not (tmp_path / "ledger.json").exists()


@pytest.mark.parametrize("value", [-7.25, "4f1a-secretish"])
def test_a_bad_metric_sample_is_unknown_without_its_value(value: Any) -> None:
    created = NOW - timedelta(minutes=2)
    points = [{"timeStamp": created.isoformat(), "maximum": value}]
    ledger = update_usage(Ledger.empty("2026-12"), [], {"app": (created, points)}, {EPOCH}, NOW)
    assert ledger.unknown
    assert not any(str(value) in entry for entry in ledger.unknown)


def _post_failing(kinds: list[str]) -> tuple[Any, list[str]]:
    """A post that fails with each of ``kinds`` in turn, then answers; it records each call."""
    calls: list[str] = []

    def post(url: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(url)
        if len(calls) <= len(kinds):
            kind = kinds[len(calls) - 1]
            raise AzError("az rest", kind, 429 if kind == "throttled" else 403)
        return {"properties": {"columns": COLUMNS, "rows": [], "nextLink": None}}

    return post, calls


def test_a_throttled_cost_query_is_retried_after_30_60_and_90_seconds() -> None:
    post, calls = _post_failing(["throttled"] * 3)
    waits: list[float] = []
    assert fetch_rows(retry_throttled(post, waits.append), "/q", {"q": 1}) == []
    assert waits == [30, 60, 90] and calls == ["/q"] * 4


def test_a_query_still_throttled_after_its_last_retry_fails_closed() -> None:
    post, calls = _post_failing(["throttled"] * 4)
    waits: list[float] = []
    with pytest.raises(AzError) as failed:
        fetch_rows(retry_throttled(post, waits.append), "/q", {"q": 1})
    assert failed.value.kind == "throttled" and waits == [30, 60, 90] and len(calls) == 4


def test_only_throttling_is_retried() -> None:
    post, calls = _post_failing(["forbidden"])
    waits: list[float] = []
    with pytest.raises(AzError) as failed:
        fetch_rows(retry_throttled(post, waits.append), "/q", {"q": 1})
    assert failed.value.kind == "forbidden" and waits == [] and len(calls) == 1
