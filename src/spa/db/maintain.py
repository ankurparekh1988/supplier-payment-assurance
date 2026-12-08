"""The table owner's maintenance of one stage's relations, before the stage's job runs.

Run as ``spa_migrator`` (the identity migrations use), never the worker, against a local
database the operator names explicitly::

    python -m spa.db.maintain --stage normalize --target 127.0.0.1:5432/spa

``--stage`` is one of ``normalize``, ``resolve``, ``detect`` or ``cases``.

It reads ``SPA_MIGRATOR_DATABASE_URL`` (and ``SPA_MIGRATOR_DATABASE_PASSWORD``), as
``spa.db.migrate`` does. Before creating any connection it requires the configured URL to
name exactly the confirmed loopback target (``postgresql+asyncpg``, an explicit port and no
query parameters, which the driver would let override the host and port). That binds the
local configuration, not the server's identity: behind a port mapping the server can't
report the endpoint it was reached on. Then, on the one connection it uses throughout, it
checks that the login is the unprivileged owner; the schema is at this code's head; every relation
of the stage is a table the owner holds; and no application role is connected (a point in
time, not admission control: no other job or maintenance may run meanwhile). It then runs
``VACUUM (ANALYZE, INDEX_CLEANUP ON)`` on each relation, under a lock wait and a statement
limit, and accepts a relation only if no warning was raised and its manual vacuum and
analyze counters advanced. Finally it reads every relation again, requiring exactly the
checked relations back: none may be left in the known adverse state (``reltuples = 0`` with
``relpages > 0``), which dead rows that an open snapshot still sees can cause.

One deadline covers connecting, the checks, the VACUUMs and the readback. Each VACUUM's
server-side statement limit is capped at the time left, so the server ends it by the
deadline even when the client has stopped waiting. Closing the connection after a failure
isn't bounded by the deadline: the error is raised once the close finishes, and nothing is
maintained after the failure.

Exit status 0 when all of that held; 1 at the first refusal or failure, after which no
further relation is maintained. Nothing retries. Logs name relations, counts and SQLSTATEs
only: never the URL, credentials or error text.
"""

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any, cast

from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db.auth import DatabaseAuth, DatabaseAuthMode
from spa.db.migrate import alembic_config
from spa.db.readiness import database_url_with_password
from spa.db.roles import ROLES
from spa.db.statistics import STAGES, Stage
from spa.settings import MigratorSettings

logger = logging.getLogger(__name__)

OWNER = "spa_migrator"
APPLICATION_ROLES = tuple(sorted(r.name for r in ROLES if r.login and r.name != OWNER))
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
DRIVER = "postgresql+asyncpg"
DEADLINE_SECONDS = 300.0  # the whole operation: connection, checks, VACUUMs, readback
LOCK_TIMEOUT_MS = 5_000
STATEMENT_TIMEOUT_MS = 120_000
VACUUM = "VACUUM (ANALYZE, INDEX_CLEANUP ON) spa.{}"

_HEAD = text("SELECT version_num FROM spa.alembic_version")  # migrate.VERSION_SCHEMA
_IDENTITY = text(
    "SELECT current_database() AS database, current_user AS role, r.rolsuper, "
    "r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, r.rolreplication "
    "FROM pg_roles r WHERE r.rolname = current_user"
)
_RELATIONS = text(
    "SELECT c.oid, c.relname, CAST(c.relkind AS text) AS relkind, n.nspname, "
    "pg_get_userbyid(c.relowner) AS owner FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.oid = ANY(CAST(:names AS regclass[]))"
)
_SESSIONS = text(
    "SELECT usename, count(*) AS n FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = ANY(CAST(:roles AS text[])) GROUP BY usename ORDER BY usename"
)
_STATE = text(
    "SELECT c.oid, c.relname, c.reltuples, c.relpages, pg_stat_get_dead_tuples(c.oid) AS dead, "
    "pg_stat_get_vacuum_count(c.oid) AS vacuums, pg_stat_get_analyze_count(c.oid) AS analyzes "
    "FROM pg_class c WHERE c.oid = ANY(CAST(:oids AS oid[]))"
)


class MaintenanceRefusedError(Exception):
    """A check before maintenance failed; nothing was maintained."""


class MaintenanceFailedError(Exception):
    """Maintenance stopped or couldn't be verified; later relations weren't maintained."""


@dataclass(frozen=True, slots=True)
class Target:
    """The local database the operator confirmed.

    Attributes:
        host (str): A loopback host.
        port (int): The port.
        database (str): The database name.
    """

    host: str
    port: int
    database: str


@dataclass(frozen=True, slots=True)
class Maintained:
    """One relation's maintenance, from the catalog and the cumulative statistics.

    Attributes:
        relation (str): The relation.
        pages (tuple[int, int]): ``relpages`` before and after.
        rows (tuple[float, float]): ``reltuples`` before and after.
        dead (tuple[int, int]): Estimated dead rows before and after (statistics, not proof).
        seconds (float): The VACUUM's duration.
    """

    relation: str
    pages: tuple[int, int]
    rows: tuple[float, float]
    dead: tuple[int, int]
    seconds: float


def parse_target(value: str) -> Target:
    """Read ``HOST:PORT/DATABASE``; only a loopback host is accepted.

    Args:
        value (str): The target as the operator wrote it.

    Returns:
        Target: The target.

    Raises:
        MaintenanceRefusedError: It isn't ``HOST:PORT/DATABASE`` on a loopback host.
    """
    endpoint, _, database = value.partition("/")
    host, _, port = endpoint.rpartition(":")
    if not port.isdigit():
        raise MaintenanceRefusedError(_TARGET_FORM)
    target = Target(host.strip("[]"), int(port), database)
    _check_target(target)
    return target


_TARGET_FORM = "the target must be HOST:PORT/DATABASE on a loopback host"


def _check_target(target: Target) -> None:
    if target.host not in LOOPBACK or not 0 < target.port < 65536 or not target.database:
        raise MaintenanceRefusedError(_TARGET_FORM)


def _check_configuration(url: URL, target: Target) -> None:
    # Compared before any engine exists: the same database name on another instance is
    # refused. Query parameters can replace the host and port (several hosts included)
    # and an omitted port is the driver's choice, so neither is accepted.
    _check_target(target)
    if url.query:
        raise MaintenanceRefusedError("the configured connection has URL query parameters")
    if url.drivername != DRIVER:
        raise MaintenanceRefusedError(f"the configured connection must use {DRIVER}")
    if (url.host, url.port, url.database) != (target.host, target.port, target.database):
        raise MaintenanceRefusedError("the configured connection isn't the confirmed target")


def code_head() -> str:
    """Return the migration head this code expects.

    Returns:
        str: The head revision.
    """
    head = ScriptDirectory.from_config(
        alembic_config("postgresql+asyncpg://", DatabaseAuth(DatabaseAuthMode.PASSWORD))
    ).get_current_head()
    return cast(str, head)


def _sqlstate(exc: DBAPIError) -> str:
    return str(getattr(exc.orig, "sqlstate", None) or "-")


async def _preflight(
    connection: AsyncConnection, stage: Stage, target: Target, head: str
) -> dict[str, int]:
    who = (await connection.execute(_IDENTITY)).mappings().first()
    if who is None or who["database"] != target.database:
        raise MaintenanceRefusedError("connected to another database than the target")
    if who["role"] != OWNER:
        raise MaintenanceRefusedError(f"maintenance must connect as {OWNER}")
    privileges = ("rolsuper", "rolbypassrls", "rolcreaterole", "rolcreatedb", "rolreplication")
    if any(who[k] for k in privileges):
        raise MaintenanceRefusedError(f"{OWNER} holds a privilege it must not")
    if (await connection.execute(_HEAD)).scalar() != head:
        raise MaintenanceRefusedError("the schema isn't at this code's migration head")
    names = STAGES[stage]
    params = {"names": [f"spa.{n}" for n in names]}
    rows = (await connection.execute(_RELATIONS, params)).mappings().all()
    if sorted(r["relname"] for r in rows) != sorted(names) or any(
        r["nspname"] != "spa" or r["relkind"] != "r" or r["owner"] != OWNER for r in rows
    ):
        raise MaintenanceRefusedError("the stage's relations aren't exactly tables the owner holds")
    roles = {"roles": list(APPLICATION_ROLES)}
    sessions = (await connection.execute(_SESSIONS, roles)).mappings().all()
    if sessions:
        connected = ", ".join(f"{r['usename']}={r['n']}" for r in sessions)
        raise MaintenanceRefusedError(f"application sessions are connected: {connected}")
    return {r["relname"]: r["oid"] for r in rows}


async def _state(connection: AsyncConnection, relations: dict[str, int]) -> dict[int, Any]:
    # Exactly the checked relations, each once under its checked name: a relation missing
    # from the read must never pass as one not in the adverse state.
    rows = (await connection.execute(_STATE, {"oids": list(relations.values())})).mappings().all()
    if sorted((r["relname"], r["oid"]) for r in rows) != sorted(relations.items()):
        raise MaintenanceFailedError("the readback didn't return exactly the checked relations")
    return {r["oid"]: r for r in rows}


async def _maintain(
    connection: AsyncConnection, stage: Stage, target: Target, head: str, deadline: float
) -> list[Maintained]:
    try:
        relations = await _preflight(connection, stage, target, head)
    except DBAPIError as exc:
        reason = f"a check couldn't be read: SQLSTATE {_sqlstate(exc)}"
        raise MaintenanceRefusedError(reason) from None
    # Fresh cumulative statistics on every read, not a snapshot cached for the session.
    await connection.execute(text("SET stats_fetch_consistency = none"))
    await connection.execute(text(f"SET lock_timeout = {LOCK_TIMEOUT_MS}"))
    warnings: list[str] = []

    def heard(_connection: object, message: Any) -> None:
        if message.severity in ("WARNING", "ERROR"):
            warnings.append(message.sqlstate or "-")

    driver = (await connection.get_raw_connection()).driver_connection
    if driver is None:
        raise MaintenanceFailedError("the connection's notices can't be observed")
    driver.add_log_listener(heard)  # asyncpg's notices for this session
    done: list[Maintained] = []
    for name in STAGES[stage]:
        oid = relations[name]
        before = (await _state(connection, {name: oid}))[oid]
        left_ms = max(1, int((deadline - time.monotonic()) * 1000))
        limit = min(STATEMENT_TIMEOUT_MS, left_ms)
        await connection.execute(text(f"SET statement_timeout = {limit}"))
        began = time.perf_counter()
        try:
            await connection.execute(text(VACUUM.format(name)))
        except DBAPIError as exc:
            raise MaintenanceFailedError(f"{name}: SQLSTATE {_sqlstate(exc)}") from None
        seconds = time.perf_counter() - began
        after = (await _state(connection, {name: oid}))[oid]
        if warnings:
            raise MaintenanceFailedError(f"{name}: warning reported ({', '.join(warnings)})")
        if not (after["vacuums"] > before["vacuums"] and after["analyzes"] > before["analyzes"]):
            raise MaintenanceFailedError(f"{name}: completion not shown by its counters")
        done.append(
            Maintained(
                name,
                (before["relpages"], after["relpages"]),
                (before["reltuples"], after["reltuples"]),
                (before["dead"], after["dead"]),
                round(seconds, 3),
            )
        )
    final = await _state(connection, relations)
    adverse = sorted(
        f"{r['relname']} (dead rows ~{r['dead']})"
        for r in final.values()
        if r["reltuples"] == 0 and r["relpages"] > 0
    )
    if adverse:
        # Typically dead rows an open snapshot still sees: they can't be removed yet.
        raise MaintenanceFailedError(f"still in the adverse state: {', '.join(adverse)}")
    return done


async def maintain(stage: Stage, target: Target, url: URL) -> list[Maintained]:
    """Maintain the stage's relations on the confirmed target, or refuse.

    Args:
        stage (Stage): The stage whose relations to maintain.
        target (Target): The confirmed local target.
        url (URL): The owner's connection, with its password applied.

    Returns:
        list[Maintained]: One entry per relation, in the stage's order.

    Raises:
        MaintenanceRefusedError: A check failed before any VACUUM.
        MaintenanceFailedError: A VACUUM failed, warned or wasn't shown complete, the
            deadline passed, or a relation is still in the adverse state.
    """
    _check_configuration(url, target)
    head = code_head()
    deadline = time.monotonic() + DEADLINE_SECONDS
    # One connection, no pool: every check and every VACUUM runs on the session checked.
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with asyncio.timeout(DEADLINE_SECONDS), engine.connect() as connection:
            autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
            return await _maintain(autocommit, stage, target, head, deadline)
    except TimeoutError:
        raise MaintenanceFailedError(f"deadline of {DEADLINE_SECONDS:.0f} s passed") from None
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Maintain one stage's relations as the table owner.

    Args:
        argv (list[str] | None): The arguments; defaults to the process arguments.

    Returns:
        int: 0 when every relation was maintained and verified, 1 otherwise.
    """
    from spa.main import log_to_stderr

    log_to_stderr()
    parser = argparse.ArgumentParser(prog="python -m spa.db.maintain")
    parser.add_argument("--stage", required=True, choices=list(STAGES))
    parser.add_argument("--target", required=True, help="HOST:PORT/DATABASE, loopback only")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        target = parse_target(args.target)
        settings = MigratorSettings()
        url = database_url_with_password(
            settings.database_url.get_secret_value(), settings.password()
        )
        done = asyncio.run(maintain(args.stage, target, url))
    except (MaintenanceRefusedError, MaintenanceFailedError) as exc:
        kind = "refused" if isinstance(exc, MaintenanceRefusedError) else "failed"
        logger.error("maintain.%s stage=%s reason=%s", kind, args.stage, exc)
        return 1
    except Exception as exc:  # never the message: it may hold connection details
        logger.error("maintain.failed stage=%s error=%s", args.stage, type(exc).__name__)
        return 1
    for m in done:
        logger.info(
            "maintain.relation name=%s pages=%d->%d rows=%.0f->%.0f dead_estimate=%d->%d "
            "seconds=%.3f",
            m.relation, *m.pages, *m.rows, *m.dead, m.seconds,
        )  # fmt: skip
    logger.info("maintain.done stage=%s relations=%d", args.stage, len(done))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
