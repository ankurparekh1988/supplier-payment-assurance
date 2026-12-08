"""The daily cost report (C14): what the project spent, per resource and meter, and what needs
the owner now.

It reports:
- month-to-date cost for every project resource, deleted ones included, with each meter
  (the meter-to-resource mapping);
- billed window days this month, and Container Apps usage against the allowance;
- the data's freshness;
- project resources still present past their ``expires_at``;
- checkpoints expiring within 7 days and within 1 day.

Exit status 1 when anything needs action (the workflow then fails and alerts). Read only,
as gh-cost: Reader and Cost Management Reader on the subscription, and Blob Data Reader on
the proofs.

Usage: python scripts/cost/c14.py --subscription <id> --window-group <name>
       --data-account <name> --out <directory>
"""

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

WINDOW_DAYS_PER_MONTH = 10
REPLICA_SECONDS_ALLOWANCE = 800_000
REPLICA_SECONDS_STOP = 640_000  # 80%: stop triggers and ingress
VCPU_PER_REPLICA = 0.25
STALE_AFTER = timedelta(days=2)
NOTICE_DAYS = (7, 1)
QUERY_API = "2023-11-01"


@dataclass(frozen=True, slots=True)
class CostRow:
    """One day of one meter on one resource.

    Attributes:
        resource_id (str): The resource, lower case.
        resource_group (str): Its group, lower case.
        meter (str): The meter's name.
        usage_date (date): The usage day.
        cost (float): Cost in the billing currency.
        quantity (float): Usage in the meter's unit.
    """

    resource_id: str
    resource_group: str
    meter: str
    usage_date: date
    cost: float
    quantity: float


@dataclass(slots=True)
class Report:
    """What the report says.

    Attributes:
        total (float): Month-to-date cost.
        by_resource (dict[str, dict[str, float]]): Cost per resource, per meter.
        window_days (int): Days this month with cost in the window group.
        replica_seconds (float): Container Apps replica-seconds this month.
        latest_usage (date | None): The newest usage day in the data.
        past_expiry (list[str]): Project resources still present past their expiry.
        notices (list[str]): Checkpoints expiring soon.
        problems (list[str]): What needs the owner now.
    """

    total: float = 0.0
    by_resource: dict[str, dict[str, float]] = field(default_factory=dict)
    window_days: int = 0
    replica_seconds: float = 0.0
    latest_usage: date | None = None
    past_expiry: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def rows_from_query(
    columns: Sequence[Mapping[str, Any]], rows: Iterable[Sequence[Any]]
) -> list[CostRow]:
    """Read Cost Management query rows by column name.

    Args:
        columns (Sequence[Mapping[str, Any]]): The query's column descriptions.
        rows (Iterable[Sequence[Any]]): Its rows, all pages.

    Returns:
        list[CostRow]: The rows.
    """
    index = {str(column["name"]).lower(): i for i, column in enumerate(columns)}
    found = []
    for row in rows:
        day = str(row[index["usagedate"]])
        found.append(
            CostRow(
                resource_id=str(row[index["resourceid"]]).lower(),
                resource_group=str(row[index["resourcegroupname"]]).lower(),
                meter=str(row[index["meter"]]),
                usage_date=date(int(day[:4]), int(day[4:6]), int(day[6:8])),
                cost=float(row[index["cost"]]),
                quantity=float(row[index["usagequantity"]]),
            )
        )
    return found


def summarize(
    rows: Sequence[CostRow],
    *,
    window_group: str,
    resources: Sequence[Mapping[str, Any]],
    proof_expiries: Mapping[str, datetime],
    now: datetime,
) -> Report:
    """Build the report.

    Args:
        rows (Sequence[CostRow]): Month-to-date cost rows.
        window_group (str): The window's resource group.
        resources (Sequence[Mapping[str, Any]]): Live project resources (``id`` and ``tags``).
        proof_expiries (Mapping[str, datetime]): Each proved checkpoint's epoch and expiry.
        now (datetime): The time of the report (UTC).

    Returns:
        Report: The report; ``problems`` lists what needs action.
    """
    report = Report()
    by_resource: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    window_dates = set()
    vcpu_seconds = 0.0
    for row in rows:
        report.total += row.cost
        by_resource[row.resource_id][row.meter] += row.cost
        if row.resource_group == window_group.lower() and row.cost > 0:
            window_dates.add(row.usage_date)
        if "vcpu" in row.meter.lower() and "/microsoft.app/" in row.resource_id:
            vcpu_seconds += row.quantity
        if report.latest_usage is None or row.usage_date > report.latest_usage:
            report.latest_usage = row.usage_date
    report.by_resource = {r: dict(m) for r, m in by_resource.items()}
    report.window_days = len(window_dates)
    # Each replica runs 0.25 vCPU, so the vCPU-seconds meter gives replica-seconds.
    report.replica_seconds = vcpu_seconds / VCPU_PER_REPLICA

    if report.latest_usage is None or now.date() - report.latest_usage > STALE_AFTER:
        report.problems.append(
            f"cost data is stale or missing (latest usage {report.latest_usage})"
        )
    if report.window_days > WINDOW_DAYS_PER_MONTH:
        report.problems.append(
            f"{report.window_days} billed window days this month, over {WINDOW_DAYS_PER_MONTH}"
        )
    if report.replica_seconds >= REPLICA_SECONDS_STOP:
        report.problems.append(
            f"{report.replica_seconds:,.0f} replica-seconds: at the stop line "
            f"({REPLICA_SECONDS_STOP:,} of {REPLICA_SECONDS_ALLOWANCE:,}); "
            "stop triggers and ingress"
        )
    for resource in resources:
        expires = (resource.get("tags") or {}).get("expires_at")
        if expires and datetime.fromisoformat(str(expires).replace("Z", "+00:00")) <= now:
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
                    f"(within {days} day(s))"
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
        f"- Month to date: **{report.total:.2f}**",
        f"- Billed window days: {report.window_days} of {WINDOW_DAYS_PER_MONTH}",
        f"- Container Apps: {report.replica_seconds:,.0f} replica-seconds of "
        f"{REPLICA_SECONDS_ALLOWANCE:,} "
        f"(stop at {REPLICA_SECONDS_STOP:,})",
        f"- Latest usage day in the data: {report.latest_usage}",
        "",
        "## Needs action" if report.problems else "## Nothing needs action",
        *(f"- {problem}" for problem in report.problems),
        *(f"  - {resource}" for resource in report.past_expiry),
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
            lines.append(f"| `{resource}` | {meter} | {cost:.2f} |")
    return "\n".join(lines) + "\n"


def _az(*args: str) -> Any:
    out = subprocess.run(["az", *args, "-o", "json"], check=True, capture_output=True, text=True)  # noqa: S603, S607
    return json.loads(out.stdout or "null")


def _query(subscription: str, today: date) -> list[CostRow]:
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": f"{today:%Y-%m}-01T00:00:00Z", "to": f"{today:%Y-%m-%d}T23:59:59Z"},
        "dataset": {
            "granularity": "Daily",
            "aggregation": {
                "cost": {"name": "Cost", "function": "Sum"},
                "usageQuantity": {"name": "UsageQuantity", "function": "Sum"},
            },
            "grouping": [
                {"type": "Dimension", "name": "ResourceId"},
                {"type": "Dimension", "name": "ResourceGroupName"},
                {"type": "Dimension", "name": "Meter"},
            ],
            "filter": {"tags": {"name": "project", "operator": "In", "values": ["spa"]}},
        },
    }
    url = (
        f"/subscriptions/{subscription}/providers/Microsoft.CostManagement/query"
        f"?api-version={QUERY_API}"
    )
    columns: list[Mapping[str, Any]] = []
    rows: list[Sequence[Any]] = []
    while url:  # every page
        page = _az("rest", "--method", "post", "--url", url, "--body", json.dumps(body))
        columns = page["properties"]["columns"]
        rows.extend(page["properties"]["rows"])
        url = page["properties"].get("nextLink") or ""
    return rows_from_query(columns, rows)


def _proof_expiries(account: str, directory: Path) -> dict[str, datetime]:
    names = _az(
        "storage", "blob", "list", "--auth-mode", "login", "--account-name", account,
        "--container-name", "checkpoint-status", "--query", "[].name",
    )  # fmt: skip
    expiries = {}
    for name in names or []:
        target = directory / "proofs" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _az(
            "storage", "blob", "download", "--auth-mode", "login", "--account-name", account,
            "--container-name", "checkpoint-status", "--name", name, "--file", str(target),
        )  # fmt: skip
        proof = json.loads(target.read_text())
        expiries[str(proof["epoch"])] = datetime.fromisoformat(str(proof["expires_at"]))
    return expiries


def main(argv: list[str] | None = None) -> int:
    """Make the report.

    Args:
        argv (list[str] | None): Arguments; defaults to the process's.

    Returns:
        int: 0 when nothing needs action, 1 otherwise.
    """
    parser = argparse.ArgumentParser(prog="c14")
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--window-group", required=True)
    parser.add_argument("--data-account", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    now = datetime.now(UTC)
    args.out.mkdir(parents=True, exist_ok=True)
    rows = _query(args.subscription, now.date())
    resources = _az("resource", "list", "--tag", "project=spa") or []
    report = summarize(
        rows,
        window_group=args.window_group,
        resources=resources,
        proof_expiries=_proof_expiries(args.data_account, args.out),
        now=now,
    )
    markdown = render(report, now)
    (args.out / "cost-report.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return 1 if report.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
