"""The attended nonterminal-age check (the owner-approved fallback, D6), as ``spa_migrator``.

Usage: python -m scripts.window.outbox_age --epoch <uuid> --evidence <file>
       [--active-since <UTC time>] [--previous <file>]

In one read-only transaction it confirms the database's window is OPEN in exactly this epoch,
then, tenant by tenant under the ordinary row policy, counts live outbox rows (PENDING or
PUBLISHED), those created more than 45 minutes ago, and the oldest one's age. Aggregates
only: no row, payload or tenant ID leaves the database. The statements are fixed and take no
input; the role's statement and lock limits bound each one, and ``TIMEOUT_SECONDS`` the whole.

Coverage is judged between actual observations (the database's clock), never dispatch times:
the first check of an active period must come within 15 minutes of its activation
(``--active-since``, read from what is deployed), and each later one within 15 minutes of the
previous check's first observation. Missing, late or unusable previous evidence is UNKNOWN,
never a fresh start. Without ``--active-since`` the window isn't active: the check is the
pre-activation qualification and judges no coverage.

A completed check prints one line, ``outbox-age: result=... epoch=...``, and writes it as
evidence. Exit 0 (ok, or qualified), 1 (a row overdue) or 3 (UNKNOWN: a coverage gap, unusable
previous evidence, or a failed check, which prints only a classification and leaves no
evidence).
"""

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.lifecycle import WindowState
from spa.db import context
from spa.db.auth import database_target
from spa.db.window import read
from spa.settings import MigratorSettings

THRESHOLD = timedelta(minutes=45)  # the sweep's own nonterminal threshold
MAX_GAP = timedelta(minutes=15)  # the longest allowed interval between observations
TIMEOUT_SECONDS = 60

_TIME = "%Y-%m-%dT%H:%M:%SZ"
_COVERAGE = frozenset(
    {"first", "kept", "gap", "out-of-order", "missing-previous", "unreadable-previous", "inactive"}
)
_FIELDS = frozenset(
    {
        "epoch",
        "active_since",
        "started_at",
        "checked_at",
        "result",
        "coverage",
        "tenants",
        "live",
        "overdue",
        "oldest_age_s",
    }
)

_READ_ONLY = text("SET TRANSACTION READ ONLY")
_CLOCK = text("SELECT clock_timestamp()")
_TENANTS = text("SELECT id FROM spa.tenant ORDER BY id")
# The same live rows and threshold as the sweep's alert query (spa.db.outbox).
_LIVE = text(
    "SELECT count(*), "
    "count(*) FILTER (WHERE o.created_at < clock_timestamp() - interval '45 minutes'), "
    "min(o.created_at), clock_timestamp() "
    "FROM spa.outbox AS o WHERE o.status IN ('PENDING', 'PUBLISHED')"
)


class UnboundError(Exception):
    """The database's window isn't OPEN in the expected epoch: nothing to vouch for."""


@dataclass(frozen=True, slots=True)
class Age:
    """What one check saw, in aggregate.

    Attributes:
        epoch (UUID): The window it was bound to.
        tenants (int): Tenants read.
        live (int): Live outbox rows, all tenants.
        overdue (int): Live rows created more than 45 minutes before their tenant was read.
        oldest_seconds (int | None): The oldest live row's age at ``checked_at``, rounded up;
            None when there are none.
        started_at (datetime): The database's clock before the first tenant was read (UTC).
        checked_at (datetime): The database's clock when the last tenant was read (UTC).
    """

    epoch: UUID
    tenants: int
    live: int
    overdue: int
    oldest_seconds: int | None
    started_at: datetime
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class Observation:
    """When a previous check observed the outbox: from its first read to its last.

    Attributes:
        started_at (datetime): Its first observation (UTC).
        checked_at (datetime): Its last observation (UTC).
    """

    started_at: datetime
    checked_at: datetime


def seconds_since(earlier: datetime, now: datetime) -> int:
    """Whole seconds from ``earlier`` to ``now``, rounded up so a crossing is never hidden.

    Args:
        earlier (datetime): The start.
        now (datetime): The end.

    Returns:
        int: The seconds, at least 0.
    """
    return max(math.ceil((now - earlier).total_seconds()), 0)


async def check(connection: AsyncConnection, epoch: UUID) -> Age:
    """Read every tenant's live outbox rows, in aggregate, for this window only.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, outside a transaction.
        epoch (UUID): The window the caller read from what is deployed.

    Returns:
        Age: The aggregates.

    Raises:
        UnboundError: The database's window isn't OPEN in this epoch.
    """
    async with connection.begin():
        # The migrator owns the schema: the transaction itself must refuse writes.
        await connection.execute(_READ_ONLY)
        window = await read(connection)
        if window.state is not WindowState.OPEN or window.epoch != epoch:
            raise UnboundError("the database's window isn't OPEN in this epoch")
        started = now = (await connection.execute(_CLOCK)).scalar_one()
        tenants = list((await connection.execute(_TENANTS)).scalars())
        live = overdue = 0
        oldest: datetime | None = None
        for tenant_id in tenants:
            # Forced row-level security applies to the migrator too: one tenant at a time.
            await context.apply(
                connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE)
            )
            count, late, first, now = (await connection.execute(_LIVE)).one()
            live, overdue = live + int(count), overdue + int(late)
            if first is not None and (oldest is None or first < oldest):
                oldest = first
    age = None if oldest is None else seconds_since(oldest, now)
    started, now = started.astimezone(UTC), now.astimezone(UTC)
    return Age(epoch, len(tenants), live, overdue, age, started, now)


def _result(age: Age, coverage: str) -> str:
    # Overdue wins: it needs the owner either way. The count is taken tenant by tenant and the
    # oldest age at the end of the read, so either one past 45 minutes is overdue.
    if age.overdue or (age.oldest_seconds or 0) > THRESHOLD.total_seconds():
        return "overdue"
    if coverage == "inactive":
        return "qualified"
    return "ok" if coverage in ("first", "kept") else "unknown"


def verdict(
    age: Age, previous: Observation | None, active_since: datetime | None
) -> tuple[str, str]:
    """The check's result and its coverage.

    Args:
        age (Age): This check.
        previous (Observation | None): The newest earlier check of this window; None if
            there is none.
        active_since (datetime | None): When this active period began; None when the window
            isn't active (the pre-activation qualification).

    Returns:
        tuple[str, str]: The result (``ok``, ``overdue``, ``unknown`` or ``qualified``) and the
        coverage (``first``, ``kept``, ``gap``, ``out-of-order``, ``missing-previous`` or
        ``inactive``).
    """
    if active_since is None:
        coverage = "inactive"
    elif active_since > age.checked_at:
        coverage = "out-of-order"
    elif previous is None or previous.checked_at < active_since:
        # Nothing observed in this period yet: only a check soon after activation is first.
        on_time = age.checked_at - active_since <= MAX_GAP
        coverage = "first" if on_time else "missing-previous"
    elif previous.checked_at > age.checked_at:
        coverage = "out-of-order"
    elif age.checked_at - previous.started_at > MAX_GAP:
        coverage = "gap"
    else:
        coverage = "kept"
    return _result(age, coverage), coverage


def _time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("not a time")
    return datetime.strptime(value, _TIME).replace(tzinfo=UTC)


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("not a count")
    return value


def read_evidence(raw: str, epoch: UUID) -> Observation:
    """A previous check's evidence, validated in full.

    Args:
        raw (str): The evidence file's text.
        epoch (UUID): The window this check is bound to.

    Returns:
        Observation: When that check observed.

    Raises:
        ValueError: Anything incomplete, of another window, or inconsistent.
    """
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or set(evidence) != _FIELDS:
        raise ValueError("not this check's evidence")
    if evidence["epoch"] != str(epoch):
        raise ValueError("evidence of another window")
    coverage = evidence["coverage"]
    if coverage not in _COVERAGE:
        raise ValueError("unknown coverage")
    if (evidence["active_since"] is None) != (coverage == "inactive"):
        raise ValueError("activation time and coverage disagree")
    if evidence["active_since"] is not None:
        _time(evidence["active_since"])
    seen = Observation(_time(evidence["started_at"]), _time(evidence["checked_at"]))
    if seen.started_at > seen.checked_at:
        raise ValueError("ends before it starts")
    live, overdue = _count(evidence["live"]), _count(evidence["overdue"])
    oldest = None if evidence["oldest_age_s"] is None else _count(evidence["oldest_age_s"])
    if (oldest is None) != (live == 0) or overdue > live:
        raise ValueError("counts disagree")
    if overdue and (oldest or 0) <= THRESHOLD.total_seconds():
        raise ValueError("an overdue row younger than 45 minutes")
    tenants = _count(evidence["tenants"])
    age = Age(epoch, tenants, live, overdue, oldest, seen.started_at, seen.checked_at)
    if evidence["result"] != _result(age, coverage):
        raise ValueError("the result doesn't follow from the evidence")
    return seen


def line(age: Age, result: str, coverage: str, active_since: datetime | None) -> str:
    """The completion line: aggregates only.

    Args:
        age (Age): The check.
        result (str): Its result.
        coverage (str): Its coverage.
        active_since (datetime | None): When this active period began; None if inactive.

    Returns:
        str: One line.
    """
    oldest = "none" if age.oldest_seconds is None else str(age.oldest_seconds)
    since = "none" if active_since is None else f"{active_since:{_TIME}}"
    return (
        f"outbox-age: result={result} epoch={age.epoch} coverage={coverage} "
        f"tenants={age.tenants} live={age.live} overdue={age.overdue} oldest_age_s={oldest} "
        f"active_since={since} started_at={age.started_at:{_TIME}} "
        f"checked_at={age.checked_at:{_TIME}}"
    )


async def _run(epoch: UUID) -> Age:
    settings = MigratorSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url,
            connect_args=dict(target.connect_args),
            poolclass=NullPool,
            hide_parameters=True,
        )
        try:
            async with engine.connect() as connection:
                return await check(connection, epoch)
        finally:
            await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Run one check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when ok or qualified, 1 when a row is overdue, 3 when UNKNOWN.
    """
    parser = argparse.ArgumentParser(prog="outbox_age")
    parser.add_argument("--epoch", type=UUID, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--active-since", type=_time)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        age = asyncio.run(asyncio.wait_for(_run(args.epoch), TIMEOUT_SECONDS))
    except Exception as exc:
        # Every failure is UNKNOWN, named by its class only.
        if isinstance(exc, UnboundError):
            reason = "window-not-open-in-epoch"
        elif isinstance(exc, TimeoutError):
            reason = "timeout"
        elif isinstance(exc, DBAPIError):
            reason = "database-error"
        else:
            reason = "error"
        # Never the exception's text: it can hold hosts, identities or SQL.
        print(f"outbox-age: result=unknown reason={reason}")
        return 3
    since: datetime | None = args.active_since
    try:
        previous = None
        if since is not None and args.previous is not None:
            previous = read_evidence(args.previous.read_text(encoding="utf-8"), args.epoch)
        result, coverage = verdict(age, previous, since)
    except (OSError, ValueError):
        result, coverage = _result(age, "unreadable-previous"), "unreadable-previous"
    args.evidence.write_text(
        json.dumps(
            {
                "epoch": str(age.epoch),
                "active_since": None if since is None else f"{since:{_TIME}}",
                "started_at": f"{age.started_at:{_TIME}}",
                "checked_at": f"{age.checked_at:{_TIME}}",
                "result": result,
                "coverage": coverage,
                "tenants": age.tenants,
                "live": age.live,
                "overdue": age.overdue,
                "oldest_age_s": age.oldest_seconds,
            }
        ),
        encoding="utf-8",
    )
    print(line(age, result, coverage, since))
    return {"ok": 0, "qualified": 0, "overdue": 1}.get(result, 3)


if __name__ == "__main__":
    raise SystemExit(main())
