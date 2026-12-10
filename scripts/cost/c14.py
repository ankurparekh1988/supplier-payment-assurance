"""The cost report (C14): what the project spent and used this month, and what needs the owner.

It reports:
- month-to-date cost per resource and meter for the project's groups, deleted resources
  included (the query is by resource ID, not by tag), and the rest of the subscription's
  spend as unattributed;
- the Container Apps management meter: any positive quantity stops new windows;
- billed window days this month, cumulative across windows, from the release manifests;
- Container Apps replica-seconds: job executions' start and end times plus the API's
  ``Replicas`` metric, kept in a monthly ledger so executions the platform stops listing,
  and windows already deleted, still count;
- the data's freshness, currency and any unknown value;
- project resources past their ``expires_at`` and checkpoint expiry notices.

``--snapshot`` runs before a destroy: it measures, marks the window's ledger entries final
and always exits 0, since a measurement must never keep a proved window running; a window
that ended this month without a final snapshot is UNKNOWN to every later report.

``--gate-expires-at`` asks whether a window may open (or be reactivated) until then: fresh,
known data, no management charge, under the stop line and within 10 billed days. Unknown is
no. The run fails (exit 1) when anything needs the owner; ``status.json`` carries ``stop``
(stop triggers and ingress now) and ``may_open``. When the report can't be made (exit 2),
``status.json`` carries ``failed`` (a classification, never the CLI's text) and no ``stop``:
the caller treats it as unknown. Read only, as gh-cost.

Usage: python -m scripts.cost.c14 --subscription <id> --window-group <name>
       --bootstrap-group <name> --data-account <name> --state-account <name> --out <dir>
       [--ledger-in <ledger.json>] [--gate-expires-at <UTC time> | --snapshot]
"""

import argparse
import itertools
import json
import math
import re
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

WINDOW_DAYS_PER_MONTH = 10
REPLICA_SECONDS_ALLOWANCE = 800_000
REPLICA_SECONDS_STOP = 640_000  # 80%: stop triggers and ingress
STALE_AFTER = timedelta(days=2)
FRESHNESS_LOOKBACK = timedelta(days=3)
NOTICE_DAYS = (7, 1)
RETENTION = timedelta(days=35)
SOFT_DELETE = timedelta(days=1)  # E3.2: soft-deleted copies may outlive retention by a day
MANAGEMENT_METER = "environment management"
LISTED_CAP = 100  # the most recent executions Container Apps keeps per job
API_MAX_REPLICAS = 1  # the API's max_replicas: an unsampled minute counts as this many
QUERY_API = "2025-03-01"
# Cost Management throttles per client type, a pool every Azure CLI caller shares: retry briefly.
THROTTLE_WAITS = (30, 60, 90)
REQUIRED_COLUMNS = ("cost", "usagequantity", "usagedate", "resourceid", "meter", "currency")
_CHECKPOINT = re.compile(r"^([^/]+/[^/]+)\.(dump|manifest\.json)$")


class QueryError(Exception):
    """The data can't be trusted to be complete; the report is UNKNOWN."""


class AzError(Exception):
    """An Azure CLI call failed; the report is UNKNOWN.

    It carries a classification only. The CLI's own error text can hold subscription and
    principal IDs, request bodies or tokens, and the run's logs are public.

    Attributes:
        command (str): The az command words, without arguments (``az rest``).
        kind (str): What went wrong, from ``classify_az_error``.
        status (int | None): The HTTP status, when the error names one.
    """

    def __init__(self, command: str, kind: str, status: int | None) -> None:
        self.command, self.kind, self.status = command, kind, status
        super().__init__(f"{command} failed: {kind}" + (f" (HTTP {status})" if status else ""))


class InventoryError(Exception):
    """The window group's inventory can't establish whether a window exists; UNKNOWN.

    Attributes:
        kind (str): ``malformed-inventory`` or ``untagged-inventory``.
        live (bool | None): True when resources exist (never taken for absent); None when the
            inventory itself can't be read.
    """

    def __init__(self, kind: str, live: bool | None, message: str) -> None:
        self.kind, self.live = kind, live
        super().__init__(message)


def window_epochs(inventory: Any) -> set[str]:
    """The window in the window group's inventory, as read without any filter.

    Args:
        inventory (Any): ``az resource list --resource-group`` output.

    Returns:
        set[str]: Empty only for a verified empty array; otherwise the one window's epoch.

    Raises:
        InventoryError: When the inventory isn't a list of resources with string IDs
            (malformed), or its resources don't carry one window's ``window_epoch`` and
            ``expires_at`` (refused: resources exist, so this is never "no window").
    """
    if not isinstance(inventory, list) or not all(
        isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] for r in inventory
    ):
        raise InventoryError(
            "malformed-inventory", None, "the window group's inventory is malformed"
        )
    tags = [r.get("tags") if isinstance(r.get("tags"), dict) else {} for r in inventory]
    epochs = {str(t.get("window_epoch") or "") for t in tags}
    expiries = {str(t.get("expires_at") or "") for t in tags}
    if inventory and (len(epochs) != 1 or len(expiries) != 1 or "" in epochs | expiries):
        raise InventoryError(
            "untagged-inventory", True, "the window group holds resources without one window's tags"
        )
    return epochs if inventory else set()


# The first match wins: authentication before authorization, both before the generic ones.
_AZ_KINDS = (
    ("throttled", r"\b429\b|too many requests|throttl"),
    ("unauthenticated", r"\b401\b|unauthorized|authenticationtoken|az login|aadsts\d+"),
    ("forbidden", r"\b403\b|forbidden|authorizationfailed|does not have authorization"),
    ("not-found", r"\b404\b|not found|notfound"),
    ("rejected", r"\b400\b|bad request|badrequest|invalid"),
    ("service-error", r"\b50[0-4]\b|internal server error|bad gateway|service unavailable"),
    ("network", r"timed out|timeout|connection (?:reset|refused|aborted|error)|max retries"),
)
# az rest reports an HTTP error as "<reason>(<body>)".
_HTTP_REASONS = {
    "too many requests": 429,
    "unauthorized": 401,
    "forbidden": 403,
    "not found": 404,
    "bad request": 400,
    "internal server error": 500,
    "bad gateway": 502,
    "service unavailable": 503,
    "gateway timeout": 504,
}


def classify_az_error(stderr: str) -> tuple[str, int | None]:
    """Classify an Azure CLI failure without keeping any of its text.

    Args:
        stderr (str): The CLI's error output.

    Returns:
        tuple[str, int | None]: The kind (``throttled``, ``unauthenticated``, ``forbidden``,
        ``not-found``, ``rejected``, ``service-error``, ``network`` or ``unclassified``) and
        the HTTP status when the error names one.
    """
    text = stderr.lower()
    kind = next((k for k, pattern in _AZ_KINDS if re.search(pattern, text)), "unclassified")
    status = next((code for reason, code in _HTTP_REASONS.items() if f"{reason}(" in text), None)
    return kind, status


def display_resource(resource_id: str) -> str:
    """A resource as the public report shows it: group and resource, no subscription.

    Args:
        resource_id (str): The resource's ARM ID.

    Returns:
        str: ``<group>/<namespace>/<type>/<name>``, or a placeholder when it has no group.
    """
    parts = resource_id.split("/")
    if len(parts) > 6 and parts[3].lower() == "resourcegroups":
        return "/".join([parts[4], *parts[6:]])
    return "(no resource)"


@dataclass(frozen=True, slots=True)
class CostRow:
    """One day of one meter on one resource.

    Attributes:
        resource_id (str): The resource, lower case; empty when the charge has none.
        meter (str): The meter's name.
        usage_date (date): The usage day.
        cost (float | None): Cost in the billing currency; None when not reported.
        quantity (float | None): Usage in the meter's unit; None when not reported.
        currency (str): The billing currency.
    """

    resource_id: str
    meter: str
    usage_date: date
    cost: float | None
    quantity: float | None
    currency: str

    @property
    def resource_group(self) -> str:
        """The resource's group, from its ID; empty when it has none."""
        parts = self.resource_id.split("/")
        return parts[4] if len(parts) > 4 and parts[3] == "resourcegroups" else ""


@dataclass(frozen=True, slots=True)
class Execution:
    """One job execution, as listed.

    Attributes:
        job (str): The job's name.
        name (str): The execution's name.
        start (datetime): When it started.
        end (datetime | None): When it ended; None while it runs.
    """

    job: str
    name: str
    start: datetime
    end: datetime | None


@dataclass(slots=True)
class Report:
    """What the report says.

    Attributes:
        total (float): Month-to-date cost in the project's groups.
        unattributed (float): The subscription's other spend this month.
        currency (str): The billing currency.
        by_resource (dict[str, dict[str, float]]): Cost per resource, per meter.
        window_days (int): Billed window days this month, with any window being gated.
        replica_seconds (float): Container Apps replica-seconds this month.
        latest_usage (date | None): The newest usage day in the data.
        past_expiry (list[str]): Project resources still present past their expiry.
        notices (list[str]): Checkpoints expiring soon.
        problems (list[str]): What needs the owner now.
        stop (bool): Stop triggers and ingress now.
    """

    total: float = 0.0
    unattributed: float = 0.0
    currency: str = ""
    by_resource: dict[str, dict[str, float]] = field(default_factory=dict)
    window_days: int = 0
    replica_seconds: float = 0.0
    latest_usage: date | None = None
    past_expiry: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    stop: bool = False

    @property
    def may_open(self) -> bool:
        """A window may open or reactivate: nothing unknown, nothing over a limit."""
        return not self.problems and not self.stop


def query_body(today: date) -> dict[str, Any]:
    """The month-to-date query: by resource and meter (two dimensions, the API's maximum).

    Args:
        today (date): The report's day (UTC).

    Returns:
        dict[str, Any]: The request body.
    """
    # Early in a month the last few days of the previous one show the data's freshness; only
    # this month's rows count towards the totals.
    start = min(today.replace(day=1), today - FRESHNESS_LOOKBACK)
    return {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": f"{start:%Y-%m-%d}T00:00:00Z", "to": f"{today:%Y-%m-%d}T23:59:59Z"},
        "dataset": {
            "granularity": "Daily",
            "aggregation": {
                "cost": {"name": "Cost", "function": "Sum"},
                "usageQuantity": {"name": "UsageQuantity", "function": "Sum"},
            },
            "grouping": [
                {"type": "Dimension", "name": "ResourceId"},
                {"type": "Dimension", "name": "Meter"},
            ],
        },
    }


def _number(value: Any) -> float | None:
    return None if value is None or value == "" else float(value)


def rows_from_query(
    columns: Sequence[Mapping[str, Any]], rows: Iterable[Sequence[Any]]
) -> list[CostRow]:
    """Read query rows by column name.

    Args:
        columns (Sequence[Mapping[str, Any]]): The query's column descriptions.
        rows (Iterable[Sequence[Any]]): Its rows, all pages.

    Returns:
        list[CostRow]: The rows.

    Raises:
        QueryError: When a column the report needs is missing.
    """
    index = {str(column["name"]).lower(): i for i, column in enumerate(columns)}
    if missing := [c for c in REQUIRED_COLUMNS if c not in index]:
        raise QueryError(f"the query returned no {', '.join(missing)} column")
    found = []
    for row in rows:
        day = str(row[index["usagedate"]])
        found.append(
            CostRow(
                resource_id=str(row[index["resourceid"]] or "").lower(),
                meter=str(row[index["meter"]]),
                usage_date=date(int(day[:4]), int(day[4:6]), int(day[6:8])),
                cost=_number(row[index["cost"]]),
                quantity=_number(row[index["usagequantity"]]),
                currency=str(row[index["currency"]] or ""),
            )
        )
    return found


def retry_throttled(
    post: Callable[[str, dict[str, Any]], dict[str, Any]],
    sleep: Callable[[float], None] | None = None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Wrap a request so a throttled one is retried after each of ``THROTTLE_WAITS``.

    Args:
        post (Callable[[str, dict[str, Any]], dict[str, Any]]): Sends one request.
        sleep (Callable[[float], None] | None): Waits that many seconds; ``time.sleep`` if None.

    Returns:
        Callable[[str, dict[str, Any]], dict[str, Any]]: The request with retries. Any other
        failure, or throttling after the last wait, is raised unchanged: still UNKNOWN.
    """

    def send(url: str, body: dict[str, Any]) -> dict[str, Any]:
        for wait in THROTTLE_WAITS:
            try:
                return post(url, body)
            except AzError as exc:
                if exc.kind != "throttled":
                    raise
            (sleep or time.sleep)(wait)
        return post(url, body)

    return send


def fetch_rows(
    post: Callable[[str, dict[str, Any]], dict[str, Any]], url: str, body: dict[str, Any]
) -> list[CostRow]:
    """Read every page: each next link is posted with the same query.

    Args:
        post (Callable[[str, dict[str, Any]], dict[str, Any]]): Sends one request.
        url (str): The first page's URL.
        body (dict[str, Any]): The query.

    Returns:
        list[CostRow]: All rows.
    """
    columns: Sequence[Mapping[str, Any]] = []
    rows: list[Sequence[Any]] = []
    next_url: str | None = url
    while next_url:
        page = post(next_url, body)["properties"]
        columns = page["columns"]
        rows.extend(page["rows"])
        next_url = page.get("nextLink")
    return rows_from_query(columns, rows)


def replica_seconds(
    executions: Iterable[Execution],
    api_points: Iterable[Mapping[str, Any]],
    now: datetime,
    *,
    since: datetime | None = None,
) -> float:
    """Replica-seconds: each job execution (one replica) plus given per-minute API replicas.

    Args:
        executions (Iterable[Execution]): Job executions; a running one counts to now.
        api_points (Iterable[Mapping[str, Any]]): Per-minute replica counts (``maximum``).
        now (datetime): The time of the report.
        since (datetime | None): Count only time after this (the month's start).

    Returns:
        float: Replica-seconds.
    """
    jobs = 0.0
    for e in executions:
        start = max(e.start, since) if since else e.start
        jobs += max(((e.end or now) - start).total_seconds(), 0.0)
    return jobs + 60.0 * sum(float(p.get("maximum") or 0) for p in api_points)


def api_seconds(
    created: datetime, points: Iterable[Mapping[str, Any]], now: datetime, since: datetime
) -> float:
    """The API's replica-seconds from its ``Replicas`` metric, conservatively.

    Every whole minute from the app's creation (or the month's start) to now counts: a sampled
    minute at its maximum, an unsampled or null minute at the app's replica limit, never zero.

    Args:
        created (datetime): When this app (this window's, though its ID repeats) was created.
        points (Iterable[Mapping[str, Any]]): One-minute samples (``timeStamp``, ``maximum``).
        now (datetime): The time of the report.
        since (datetime): The month's start.

    Returns:
        float: Replica-seconds, an upper bound where samples are missing.

    Raises:
        QueryError: For a sample that can't be a replica count.
    """
    start = max(created, since).replace(second=0, microsecond=0)
    minutes = max(int((now - start).total_seconds() // 60), 0)
    known: dict[int, float] = {}
    for point in points:
        value = point.get("maximum")
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = math.nan
        # Never the sample itself: the report and its logs are public.
        if not math.isfinite(number) or number < 0:
            raise QueryError("the API's Replicas metric holds an impossible sample")
        index = int((_utc(str(point["timeStamp"])) - start).total_seconds() // 60)
        if 0 <= index < minutes:
            known[index] = number
    return 60.0 * sum(known.get(i, float(API_MAX_REPLICAS)) for i in range(minutes))


@dataclass(slots=True)
class Ledger:
    """The month's usage record, carried between reports.

    Attributes:
        month (str): ``YYYY-MM``.
        executions (list[Execution]): Every job execution seen this month.
        api (dict[str, float]): API replica-seconds per ``<epoch>|<app>``.
        finals (set[str]): Windows whose final snapshot was complete.
        unknown (list[str]): Why the month's usage can't be fully known; never cleared.
    """

    month: str
    executions: list[Execution]
    api: dict[str, float]
    finals: set[str]
    unknown: list[str]

    @classmethod
    def empty(cls, month: str) -> "Ledger":
        """A month with nothing recorded yet.

        Args:
            month (str): ``YYYY-MM``.

        Returns:
            Ledger: The ledger.
        """
        return cls(month, [], {}, set(), [])

    def to_json(self) -> str:
        """Serialize.

        Returns:
            str: JSON.
        """
        executions = [
            asdict(e) | {"start": e.start.isoformat(), "end": e.end.isoformat() if e.end else None}
            for e in self.executions
        ]
        return json.dumps(
            {"month": self.month, "executions": executions, "api": self.api,
             "finals": sorted(self.finals), "unknown": self.unknown},
            indent=1,
        )  # fmt: skip

    @classmethod
    def from_json(cls, raw: str) -> "Ledger":
        """Parse.

        Args:
            raw (str): JSON.

        Returns:
            Ledger: The ledger.
        """
        data = json.loads(raw)
        executions = [
            Execution(e["job"], e["name"], _utc(e["start"]), _utc(e["end"]) if e["end"] else None)
            for e in data["executions"]
        ]
        api = {k: float(v) for k, v in data["api"].items()}
        return cls(data["month"], executions, api, set(data["finals"]), list(data["unknown"]))


def update_usage(
    ledger: Ledger,
    listed: Sequence[Execution],
    apps: Mapping[str, tuple[datetime, Sequence[Mapping[str, Any]]]],
    live: set[str],
    now: datetime,
    *,
    snapshot: bool = False,
) -> Ledger:
    """Add what is listed now; anything that can't be known stays unknown for the month.

    Args:
        ledger (Ledger): The month so far.
        listed (Sequence[Execution]): Executions listed now.
        apps (Mapping[str, tuple[datetime, Sequence[Mapping[str, Any]]]]): Each live API's
            creation time and ``Replicas`` samples.
        live (set[str]): Epochs whose resources exist now.
        now (datetime): The time of the report.
        snapshot (bool): A final snapshot before a destroy: the window is final only if this
            and everything before it is complete.

    Returns:
        Ledger: The updated ledger.
    """
    since = datetime.strptime(ledger.month, "%Y-%m").replace(tzinfo=UTC)
    executions, gaps = merge_ledger(ledger.executions, listed, since=since)
    found = [f"{job}: executions may have been missed (listing full)" for job in gaps]
    found += [
        f"{e.job}/{e.name}: impossible times"
        for e in listed
        if (e.end or now) < e.start or e.start > now
    ]
    api = dict(ledger.api)
    if apps and len(live) != 1:
        found.append("API replicas can't be attributed to one window")
    else:
        for app, (created, points) in apps.items():
            key = f"{next(iter(live))}|{app}"
            try:
                api[key] = max(api.get(key, 0.0), api_seconds(created, points, now, since))
            except QueryError as exc:
                found.append(str(exc))
    unknown = list(ledger.unknown)
    for reason in found:
        if not any(entry.endswith(reason) for entry in unknown):
            unknown.append(f"{now:%Y-%m-%d %H:%M} {reason}")
    finals = set(ledger.finals)
    if snapshot:
        if unknown:
            unknown += [
                f"{now:%Y-%m-%d %H:%M} window {e}: final snapshot incomplete" for e in sorted(live)
            ]
        else:
            finals |= live
    return Ledger(ledger.month, executions, api, finals, unknown)


def merge_ledger(
    ledger: Sequence[Execution],
    listed: Sequence[Execution],
    *,
    listed_cap: int = LISTED_CAP,
    since: datetime | None = None,
) -> tuple[list[Execution], list[str]]:
    """Add what the platform lists now to the month's ledger.

    Args:
        ledger (Sequence[Execution]): Executions recorded by earlier reports.
        listed (Sequence[Execution]): Executions listed now (the newest, up to a cap per job).
        listed_cap (int): How many the platform lists per job at most.
        since (datetime | None): The month's start: a full listing reaching back before it
            covers the whole month.

    Returns:
        tuple[list[Execution], list[str]]: The merged ledger, and the jobs whose listing is
            full and newer than anything recorded: executions may have been missed.
    """
    merged = {(e.job, e.name): e for e in ledger}
    merged.update({(e.job, e.name): e for e in listed})
    gaps = []
    for job in sorted({e.job for e in listed}):
        shown = [e for e in listed if e.job == job]
        known = [e.start for e in ledger if e.job == job]
        oldest = min(e.start for e in shown)
        reaches_back = since is not None and oldest <= since
        if len(shown) >= listed_cap and not reaches_back and (not known or oldest > max(known)):
            gaps.append(job)
    return sorted(merged.values(), key=lambda e: (e.start, e.job, e.name)), gaps


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def window_intervals(
    records: Iterable[Mapping[str, Any]], *, live_epochs: set[str], now: datetime
) -> tuple[dict[str, tuple[datetime, datetime]], list[str]]:
    """Each window's lifetime, from its first apply attempt to its end (or now, while live).

    An attempt is recorded before its apply starts, so a failed apply or one crossing
    midnight counts. A window ends at its destroy, or, when a failed apply left nothing, at the
    record that says so. A window gone with neither is unknown; the others still count.

    Args:
        records (Iterable[Mapping[str, Any]]): Release manifests (``applied_at``) and apply
            records (``apply-start`` with ``started_at``, ``apply-ended-empty`` with
            ``ended_at``), each with its epoch and stage.
        live_epochs (set[str]): Epochs whose resources exist now.
        now (datetime): The time of the report.

    Returns:
        tuple[dict[str, tuple[datetime, datetime]], list[str]]: Start and end per epoch, and
            the windows whose days can't be known.
    """
    applies: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in records:
        applies[str(record["epoch"])].append(record)
    intervals, unknown = {}, []
    for epoch, found in applies.items():
        starts = [
            _utc(str(r.get("applied_at") or r.get("started_at")))
            for r in found
            if r.get("applied_at") or r.get("started_at")
        ]
        ends = [
            _utc(str(r["applied_at"]))
            for r in found
            if r.get("stage") == "destroy" and r.get("applied_at")
        ] + [_utc(str(r["ended_at"])) for r in found if r.get("kind") == "apply-ended-empty"]
        if not starts:
            unknown.append(f"window {epoch} has records but no start")
        elif epoch in live_epochs:
            intervals[epoch] = (min(starts), now)
        elif ends:
            intervals[epoch] = (min(starts), max(ends))
        else:
            unknown.append(f"window {epoch} is gone with no end record: its days are unknown")
    unknown += [
        f"window {e} is live with no release record" for e in sorted(live_epochs - applies.keys())
    ]
    return intervals, unknown


def billed_days(intervals: Mapping[str, tuple[datetime, datetime]], month: date) -> int:
    """Distinct UTC days of the month that any window touched.

    Args:
        intervals (Mapping[str, tuple[datetime, datetime]]): Window lifetimes.
        month (date): Any day of the month.

    Returns:
        int: Billed window days.
    """
    days = set()
    for start, end in intervals.values():
        day = start.date()
        while day <= end.date():
            if (day.year, day.month) == (month.year, month.month):
                days.add(day)
            day += timedelta(days=1)
    return len(days)


def days_over_limit(
    intervals: Mapping[str, tuple[datetime, datetime]], start: datetime, end: datetime
) -> list[str]:
    """Each month a window from start to end would push over its billed-day limit.

    Args:
        intervals (Mapping[str, tuple[datetime, datetime]]): Other windows' lifetimes.
        start (datetime): When the gated window would start (or now, if it has).
        end (datetime): Its expiry.

    Returns:
        list[str]: One line per month over the limit; empty when it fits.
    """
    planned = dict(intervals) | {"gated": (start, end)}
    over, month = [], start.date().replace(day=1)
    while month <= end.date():
        days = billed_days(planned, month)
        if days > WINDOW_DAYS_PER_MONTH:
            over.append(
                f"{month:%Y-%m}: {days} billed window days with this window, "
                f"over {WINDOW_DAYS_PER_MONTH}"
            )
        month = (month + timedelta(days=32)).replace(day=1)
    return over


def overdue_checkpoints(
    blobs: Iterable[Mapping[str, Any]],
    created: Mapping[str, datetime | None],
    now: datetime,
) -> list[str]:
    """Checkpoint blobs, versions or soft-deleted copies kept past their retention deadline.

    The deadline is the checkpoint's own creation (its manifest's ``created_at``) plus 35 days,
    and one more day for a soft-deleted copy (E3.2). Upload time never extends it, and the
    lifecycle policy's delay is no allowance: anything past the deadline is reported.

    Args:
        blobs (Iterable[Mapping[str, Any]]): ``az storage blob list --include vd`` entries.
        created (Mapping[str, datetime | None]): Each ``<epoch>/<generation>``'s creation time,
            from its manifest; None when it couldn't be read.
        now (datetime): The time of the check.

    Returns:
        list[str]: Each overdue, unattributable or unexpected blob, for attended disposition.
    """
    overdue = []
    for blob in blobs:
        name = str(blob["name"])
        if blob.get("deleted"):
            what = "soft-deleted"
        elif blob.get("versionId") and not blob.get("isCurrentVersion"):
            what = f"version {blob['versionId']}"
        else:
            what = "current"
        match = _CHECKPOINT.match(name)
        if match is None:
            overdue.append(f"{name} (not a checkpoint)")
            continue
        made = created.get(match.group(1))
        if made is None:
            overdue.append(f"{name} (creation unknown)")
        elif now > made + RETENTION + (SOFT_DELETE if blob.get("deleted") else timedelta(0)):
            overdue.append(f"{name} ({what})")
    return overdue


def summarize(
    rows: Sequence[CostRow],
    *,
    project_groups: Sequence[str],
    resources: Sequence[Mapping[str, Any]],
    proof_expiries: Mapping[str, datetime],
    used_seconds: float,
    window_days: int,
    now: datetime,
    unknowns: Sequence[str] = (),
    over_limit: Sequence[str] = (),
) -> Report:
    """Build the report.

    Args:
        rows (Sequence[CostRow]): Month-to-date cost rows, the whole subscription.
        project_groups (Sequence[str]): The project's resource groups.
        resources (Sequence[Mapping[str, Any]]): Live project resources (``id``, ``tags``).
        proof_expiries (Mapping[str, datetime]): Each proved checkpoint's epoch and expiry.
        used_seconds (float): Replica-seconds this month.
        window_days (int): Billed window days this month.
        now (datetime): The time of the report (UTC).
        unknowns (Sequence[str]): Measurements that couldn't be completed.
        over_limit (Sequence[str]): Months a gated window would push over the day limit.

    Returns:
        Report: The report; ``problems`` lists what needs the owner.
    """
    report = Report(window_days=window_days, replica_seconds=used_seconds)
    groups = {g.lower() for g in project_groups}
    by_resource: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    currencies, unknown_cost = set(), 0
    for row in rows:
        currencies.add(row.currency)
        if row.cost is None:
            unknown_cost += 1
        # The report is public: another project's resource is never named.
        where = (
            display_resource(row.resource_id)
            if row.resource_group in groups
            else "a resource outside the project's groups"
        )
        if MANAGEMENT_METER in row.meter.lower() and (row.cost is None or row.quantity is None):
            report.problems.append(
                f"management meter value unknown on {where} "
                f"({row.usage_date}): stop new windows until it is known"
            )
        if MANAGEMENT_METER in row.meter.lower() and (
            (row.cost or 0) > 0 or (row.quantity or 0) > 0
        ):
            report.problems.append(
                f"management meter positive on {where} "
                f"({row.usage_date}): stop new windows, close attended, price the fallback"
            )
        if report.latest_usage is None or row.usage_date > report.latest_usage:
            report.latest_usage = row.usage_date
        if (row.usage_date.year, row.usage_date.month) != (now.year, now.month):
            continue
        if row.resource_group in groups:
            report.total += row.cost or 0.0
            by_resource[row.resource_id][row.meter] += row.cost or 0.0
        else:
            report.unattributed += row.cost or 0.0
    report.by_resource = {r: dict(m) for r, m in by_resource.items()}
    report.currency = ",".join(sorted(currencies))
    if unknown_cost:
        report.problems.append(f"{unknown_cost} row(s) with unknown cost")
    if "" in currencies:
        report.problems.append("billing currency unknown on some rows")
    if len(currencies) > 1:
        report.problems.append(f"two or more billing currencies: {report.currency}")
    if report.latest_usage is None or now.date() - report.latest_usage > STALE_AFTER:
        report.problems.append(
            f"cost data is stale or missing (latest usage {report.latest_usage})"
        )
    report.problems += [f"replica-seconds unknown: {u}" for u in unknowns]
    # Unknown headroom is no headroom: stop triggers and ingress, attended.
    report.stop = bool(unknowns)
    if window_days > WINDOW_DAYS_PER_MONTH:
        report.problems.append(
            f"{window_days} billed window days this month, over {WINDOW_DAYS_PER_MONTH}"
        )
    report.problems += list(over_limit)
    if used_seconds >= REPLICA_SECONDS_STOP:
        report.stop = True
        report.problems.append(
            f"{used_seconds:,.0f} replica-seconds: at the stop line ({REPLICA_SECONDS_STOP:,} "
            f"of {REPLICA_SECONDS_ALLOWANCE:,}); stop triggers and ingress, measure headroom (E4)"
        )
    for resource in resources:
        expires = (resource.get("tags") or {}).get("expires_at")
        if expires and _utc(str(expires)) <= now:
            report.past_expiry.append(str(resource["id"]))
    if report.past_expiry:
        report.problems.append(
            f"{len(report.past_expiry)} resource(s) still present past their expiry"
        )
    for epoch, expires_at in sorted(proof_expiries.items(), key=lambda item: item[1]):
        left = expires_at - now
        for days in sorted(NOTICE_DAYS):
            if left <= timedelta(days=days):
                report.notices.append(
                    f"checkpoint of window {epoch} expires {expires_at:%Y-%m-%d %H:%M} UTC "
                    f"(within {days} day(s)): record its disposition"
                )
                break
    return report


def render(report: Report, now: datetime) -> str:
    """The report as Markdown.

    Args:
        report (Report): The report.
        now (datetime): When it was made.

    Returns:
        str: Markdown.
    """
    lines = [
        f"# Cost report {now:%Y-%m-%d %H:%M} UTC",
        "",
        f"- Month to date, project: **{report.total:.2f} {report.currency}**",
        f"- Elsewhere in the subscription (unattributed, not itemised): {report.unattributed:.2f}",
        f"- Billed window days: {report.window_days} of {WINDOW_DAYS_PER_MONTH}",
        f"- Container Apps: {report.replica_seconds:,.0f} replica-seconds of "
        f"{REPLICA_SECONDS_ALLOWANCE:,} (stop at {REPLICA_SECONDS_STOP:,})",
        f"- Latest usage day in the data: {report.latest_usage}",
        f"- May open or reactivate a window: {'yes' if report.may_open else 'no'}",
        "",
        "## Needs action" if report.problems else "## Nothing needs action",
        *(f"- {problem}" for problem in report.problems),
        *(f"  - {display_resource(resource)}" for resource in report.past_expiry),
        "",
        "## Checkpoint notices",
        *(f"- {notice}" for notice in report.notices or ["none"]),
        "",
        "## Cost by resource and meter",
        "",
        "| Resource | Meter | Cost |",
        "| --- | --- | --- |",
    ]
    for resource, meters in sorted(report.by_resource.items()):
        for meter, cost in sorted(meters.items()):
            lines.append(f"| `{display_resource(resource)}` | {meter} | {cost:.2f} |")
    return "\n".join(lines) + "\n"


def render_failure(error: AzError | InventoryError | QueryError, now: datetime) -> str:
    """The report when it couldn't be made: UNKNOWN, with the classified cause only.

    Args:
        error (AzError | InventoryError | QueryError): What stopped it.
        now (datetime): When it was attempted.

    Returns:
        str: Markdown.
    """
    return "\n".join(
        [
            f"# Cost report {now:%Y-%m-%d %H:%M} UTC",
            "",
            f"**UNKNOWN**: the report couldn't be made ({error}).",
            "",
            "- May open or reactivate a window: no",
            "- The last valid ledger is kept; nothing in this run counts as a measurement.",
            "",
        ]
    )


def _az(*args: str) -> Any:
    # Only the command words name the call; its arguments can hold identifiers.
    command = " ".join(["az", *itertools.takewhile(lambda a: not a.startswith("-"), args)])
    try:
        out = subprocess.run(  # noqa: S603
            ["az", *args, "-o", "json"],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise AzError(command, *classify_az_error(exc.stderr or "")) from None
    try:
        return json.loads(out.stdout or "null")
    except json.JSONDecodeError:
        raise AzError(command, "unreadable-response", None) from None


def _post(url: str, body: dict[str, Any]) -> dict[str, Any]:
    return dict(_az("rest", "--method", "post", "--url", url, "--body", json.dumps(body)))


def _blobs(account: str, container: str, directory: Path) -> list[Any]:
    names = _az(
        "storage", "blob", "list", "--auth-mode", "login", "--account-name", account,
        "--container-name", container, "--query", "[].name",
    )  # fmt: skip
    found = []
    for name in names or []:
        target = directory / container / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _az(
            "storage", "blob", "download", "--auth-mode", "login", "--account-name", account,
            "--container-name", container, "--name", name, "--file", str(target),
        )  # fmt: skip
        found.append(json.loads(target.read_text(encoding="utf-8")))
    return found


def _listed(
    group: str, month_start: datetime
) -> tuple[list[Execution], dict[str, tuple[datetime, list[Any]]]]:
    executions: list[Execution] = []
    apps: dict[str, tuple[datetime, list[Any]]] = {}
    for job in (
        _az("containerapp", "job", "list", "--resource-group", group, "--query", "[].name") or []
    ):
        for item in (
            _az(
                "containerapp", "job", "execution", "list", "--name", job, "--resource-group", group
            )
            or []
        ):
            props = item["properties"]
            end = props.get("endTime")
            executions.append(
                Execution(job, item["name"], _utc(props["startTime"]), _utc(end) if end else None)
            )
    query = "[].{id: id, created: systemData.createdAt}"
    for app in _az("containerapp", "list", "--resource-group", group, "--query", query) or []:
        # This window's app only: the ID repeats every window, its creation time doesn't.
        created = _utc(str(app["created"]))
        metric = _az(
            "monitor", "metrics", "list", "--resource", app["id"], "--metric", "Replicas",
            "--interval", "PT1M", "--aggregation", "Maximum",
            "--start-time", max(created, month_start).isoformat(),
            "--end-time", datetime.now(UTC).isoformat(),
        )  # fmt: skip
        points = [p for series in metric["value"][0]["timeseries"] for p in series["data"]]
        apps[str(app["id"])] = (created, points)
    return executions, apps


def _measure(
    args: argparse.Namespace, now: datetime, known: dict[str, Any]
) -> tuple[Report, Ledger]:
    """Read everything the report needs; any failed read raises.

    Args:
        args (argparse.Namespace): The parsed arguments.
        now (datetime): The time of the report (UTC).
        known (dict[str, Any]): Filled in as facts become known (``live``), so a failure
            can still say what was established before it.

    Returns:
        tuple[Report, Ledger]: The report and the month's updated ledger.

    Raises:
        AzError: An Azure CLI call failed.
        QueryError: The cost data is incomplete.
    """
    month = f"{now:%Y-%m}"
    month_start = datetime(now.year, now.month, 1, tzinfo=UTC)
    unknowns: list[str] = []

    url = (
        f"/subscriptions/{args.subscription}/providers/Microsoft.CostManagement/query"
        f"?api-version={QUERY_API}"
    )
    # Liveness only from the window group's own, unfiltered inventory: a successfully read empty
    # array is the only "no window"; anything else proves one window or refuses.
    live = window_epochs(_az("resource", "list", "--resource-group", args.window_group))
    known["live"] = bool(live)
    resources = _az("resource", "list", "--tag", "project=spa") or []
    # A snapshot only measures: a throttled cost query must never lose the window's usage.
    rows, proofs, manifests = [], [], []
    if not args.snapshot:
        rows = fetch_rows(retry_throttled(_post), url, query_body(now.date()))
        proofs = _blobs(args.data_account, "checkpoint-status", args.out)
        manifests = [
            m for m in _blobs(args.state_account, "release-manifests", args.out) if "stage" in m
        ]

    intervals, unknown_days = window_intervals(manifests, live_epochs=live, now=now)
    unknowns += unknown_days
    days = billed_days(intervals, now.date())
    over: list[str] = []
    if args.gate_expires_at:
        # Every month the window would touch, this one and any after it.
        others = {e: span for e, span in intervals.items() if e not in live}
        start = min([now, *(intervals[e][0] for e in live if e in intervals)])
        over = days_over_limit(others, start, _utc(args.gate_expires_at))

    ledger = Ledger.empty(month)
    if args.ledger_in is not None and args.ledger_in.exists():
        carried = Ledger.from_json(args.ledger_in.read_text(encoding="utf-8"))
        ledger = carried if carried.month == month else ledger
    listed, apps = _listed(args.window_group, month_start) if live else ([], {})
    ledger = update_usage(ledger, listed, apps, live, now, snapshot=args.snapshot)
    # A window that ended this month can no longer list its executions: only its complete
    # final snapshot, taken just before its destroy, has them.
    unknowns += [
        f"window {epoch} ended with no complete final usage snapshot"
        for epoch, (_, end) in sorted(intervals.items())
        if month_start <= end < now and epoch not in ledger.finals
    ]
    unknowns += ledger.unknown
    used = replica_seconds(ledger.executions, [], now, since=month_start) + sum(ledger.api.values())

    return summarize(
        rows,
        project_groups=(args.window_group, args.bootstrap_group),
        resources=resources,
        proof_expiries={str(p["epoch"]): _utc(str(p["expires_at"])) for p in proofs},
        used_seconds=used,
        window_days=days,
        now=now,
        unknowns=unknowns,
        over_limit=over,
    ), ledger


def main(argv: list[str] | None = None) -> int:
    """Make the report.

    Args:
        argv (list[str] | None): Arguments; defaults to the process's.

    Returns:
        int: 0 when nothing needs the owner, 1 when something does, 2 when the report
        couldn't be made (UNKNOWN).
    """
    parser = argparse.ArgumentParser(prog="c14")
    for name in (
        "--subscription",
        "--window-group",
        "--bootstrap-group",
        "--data-account",
        "--state-account",
    ):
        parser.add_argument(name, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ledger-in", type=Path)
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--gate-expires-at")
    which.add_argument("--snapshot", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    now = datetime.now(UTC)
    args.out.mkdir(parents=True, exist_ok=True)
    known: dict[str, Any] = {"live": None}
    try:
        report, ledger = _measure(args, now, known)
    except (AzError, InventoryError, QueryError) as exc:
        # UNKNOWN, never a decision: no stop value, no ledger (the last valid one stays the
        # newest), and only the classified cause, since the run's logs are public.
        if isinstance(exc, AzError):
            kind, http_status, live = exc.kind, exc.status, known["live"]
        elif isinstance(exc, InventoryError):
            kind, http_status, live = exc.kind, None, exc.live
        else:
            kind, http_status, live = "incomplete-response", None, known["live"]
        (args.out / "ledger.json").unlink(missing_ok=True)
        (args.out / "status.json").write_text(
            json.dumps(
                {"failed": kind, "http_status": http_status, "may_open": False, "live": live}
            ),
            encoding="utf-8",
        )
        markdown = render_failure(exc, now)
        (args.out / "cost-report.md").write_text(markdown, encoding="utf-8")
        print(markdown)
        return 2
    (args.out / "ledger.json").write_text(ledger.to_json(), encoding="utf-8")
    (args.out / "status.json").write_text(
        json.dumps(
            {
                "stop": report.stop,
                "may_open": report.may_open,
                "live": known["live"],
                "reported_at": f"{now:%Y-%m-%dT%H:%M:%SZ}",
            }
        ),
        encoding="utf-8",
    )
    markdown = render(report, now)
    (args.out / "cost-report.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0 if args.snapshot else (1 if report.problems else 0)


if __name__ == "__main__":
    raise SystemExit(main())
