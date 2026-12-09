"""The attended nonterminal-age check (the owner-approved fallback, D6), as ``spa_migrator``.

Usage: python -m scripts.window.outbox_age --epoch <uuid> --evidence <file> [--previous <file>]

In one read-only transaction it confirms the database's window is OPEN in exactly this epoch,
then, tenant by tenant under the ordinary row policy, counts live outbox rows (PENDING or
PUBLISHED), those created more than 45 minutes ago, and the oldest one's age. Aggregates
only: no row, payload or tenant ID leaves the database. The statements are fixed and take no
input; the role's statement and lock limits bound each one, and ``TIMEOUT_SECONDS`` the whole.

A completed check prints one line, ``outbox-age: result=... epoch=...``, and writes it as
evidence; the previous check's evidence for the same epoch gives the coverage gap, and a gap
over 15 minutes is UNKNOWN. Exit 0 (ok), 1 (a row overdue) or 3 (UNKNOWN: a gap, unusable
previous evidence, or a failed check, which prints only a classification and leaves no
evidence).
"""

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
MAX_GAP = timedelta(minutes=15)  # the longest allowed interval between checks
TIMEOUT_SECONDS = 60

_READ_ONLY = text("SET TRANSACTION READ ONLY")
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
        overdue (int): Live rows created more than 45 minutes ago.
        oldest_seconds (int | None): The oldest live row's age; None when there are none.
        checked_at (datetime): The database's clock at the end of the read (UTC).
    """

    epoch: UUID
    tenants: int
    live: int
    overdue: int
    oldest_seconds: int | None
    checked_at: datetime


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
        tenants = list((await connection.execute(_TENANTS)).scalars())
        live = overdue = 0
        oldest: datetime | None = None
        now = datetime.now(UTC)
        for tenant_id in tenants:
            # Forced row-level security applies to the migrator too: one tenant at a time.
            await context.apply(
                connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE)
            )
            count, late, first, now = (await connection.execute(_LIVE)).one()
            live, overdue = live + int(count), overdue + int(late)
            if first is not None and (oldest is None or first < oldest):
                oldest = first
    age = None if oldest is None else max(int((now - oldest).total_seconds()), 0)
    return Age(epoch, len(tenants), live, overdue, age, now.astimezone(UTC))


def verdict(age: Age, previous: datetime | None) -> tuple[str, str]:
    """The check's result and its coverage against the previous check of this window.

    Args:
        age (Age): This check.
        previous (datetime | None): When the previous check of this window completed; None
            for the window's first.

    Returns:
        tuple[str, str]: The result (``ok``, ``overdue`` or ``unknown``) and the coverage
        (``first``, ``kept``, ``gap`` or ``out-of-order``). Overdue wins: it needs the owner
        either way.
    """
    if previous is None:
        coverage = "first"
    elif previous > age.checked_at:
        coverage = "out-of-order"
    elif age.checked_at - previous > MAX_GAP:
        coverage = "gap"
    else:
        coverage = "kept"
    if age.overdue:
        return "overdue", coverage
    return ("ok" if coverage in ("first", "kept") else "unknown"), coverage


def line(age: Age, result: str, coverage: str) -> str:
    """The completion line: aggregates only.

    Args:
        age (Age): The check.
        result (str): Its result.
        coverage (str): Its coverage.

    Returns:
        str: One line.
    """
    oldest = "none" if age.oldest_seconds is None else str(age.oldest_seconds)
    return (
        f"outbox-age: result={result} epoch={age.epoch} coverage={coverage} "
        f"tenants={age.tenants} live={age.live} overdue={age.overdue} oldest_age_s={oldest} "
        f"checked_at={age.checked_at:%Y-%m-%dT%H:%M:%SZ}"
    )


def _previous(path: Path | None, epoch: UUID) -> datetime | None:
    """The previous check's completion time; raises ValueError for unusable evidence."""
    if path is None:
        return None
    evidence = json.loads(path.read_text(encoding="utf-8"))
    if evidence.get("epoch") != str(epoch):
        raise ValueError("evidence of another window")
    at = datetime.strptime(str(evidence.get("checked_at")), "%Y-%m-%dT%H:%M:%SZ")
    return at.replace(tzinfo=UTC)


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
        int: 0 when ok, 1 when a row is overdue, 3 when UNKNOWN.
    """
    parser = argparse.ArgumentParser(prog="outbox_age")
    parser.add_argument("--epoch", type=UUID, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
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
    try:
        result, coverage = verdict(age, _previous(args.previous, args.epoch))
    except (OSError, ValueError, AttributeError):
        result, coverage = "unknown", "unreadable-previous"
    shown = line(age, result, coverage)
    args.evidence.write_text(
        json.dumps(
            {
                "epoch": str(age.epoch),
                "checked_at": f"{age.checked_at:%Y-%m-%dT%H:%M:%SZ}",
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
    print(shown)
    return {"ok": 0, "overdue": 1}.get(result, 3)


if __name__ == "__main__":
    raise SystemExit(main())
