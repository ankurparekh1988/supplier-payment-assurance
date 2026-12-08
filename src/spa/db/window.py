"""The hosted window's start and close steps, each refusing when an earlier one hasn't held.

The deployment workflow runs these in order; each step also checks, from the catalog,
the preconditions it can see, so a step run out of order refuses instead of trusting the
caller. Start (resumable; one epoch per window)::

    begin-restore --epoch E     every runtime login and the checkpoint role fenced; a
                                re-run in the same epoch resumes (no second restore)
    obligations, reconcile      only in RESTORING for epoch E, before any access
    logins --enable spa_worker spa_dispatcher
    (controlled startup jobs)
    advance --to OPEN           exactly the startup logins enabled; the API, scanner and
                                checkpoint role fenced with no session; no temporary
                                membership left by the restore
    logins --enable spa_app

Close::

    advance --to CLOSING
    leases                      zero live leases after the drain
    cut ROLE...                 NOLOGIN, terminate, zero sessions; then probe-login per
                                identity proves a reconnect is refused
    advance --to CLOSED         every runtime login fenced, no session, no live lease

Run as ``python -m spa.db.window <step>``. Transitions, leases and obligations run as
``spa_migrator`` (``SPA_MIGRATOR_DATABASE_*``); login fences and the cut as the
administrator (``SPA_PROVISION_DATABASE_*``); ``probe-login`` as the identity being
probed (``SPA_DATABASE_*``). Output names states, roles and counts only.
"""

import argparse
import asyncio
import hashlib
import sys
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.lifecycle import Gate, RunMode, UnconfiguredWindow, WindowState
from spa.app.staging import StagingPruned, StagingPruner
from spa.db import context
from spa.db.auth import DatabaseTarget, database_target
from spa.db.ingest import PostgresStagingStore
from spa.db.roles import ROLE_NAMES, RUNTIME_LOGINS
from spa.settings import MigratorSettings, ProbeSettings, ProvisionSettings

CHECKPOINT = "spa_checkpoint"
UNFENCEABLE = frozenset({"spa_scanner"})
"""Login roles never unfenced in CP1: the scanner has no grants until its own work item."""
STARTUP_LOGINS = frozenset({"spa_worker", "spa_dispatcher"})
CUT_TIMEOUT_SECONDS = 10.0
OBLIGATION_RUNS = 20


def _lock_key(name: str) -> int:
    # Derived as every advisory key here is: SHA-256 over the length-prefixed name.
    encoded = name.encode("utf-8")
    digest = hashlib.sha256(len(encoded).to_bytes(4, "big") + encoded).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


WINDOW_LOCK_KEY = _lock_key("spa.window")
"""The key migration 0009's transition (exclusive) and admission (shared) take."""

_READ = text("SELECT state, epoch, seq FROM spa.window_state")
_HOLD = text(f"SELECT pg_catalog.pg_advisory_xact_lock_shared({WINDOW_LOCK_KEY})")
_HOLD_SESSION = text(f"SELECT pg_catalog.pg_advisory_lock_shared({WINDOW_LOCK_KEY})")
_RELEASE_SESSION = text(f"SELECT pg_catalog.pg_advisory_unlock_shared({WINDOW_LOCK_KEY})")
_OUTSIDE_MEMBERS = text(
    "SELECT m.rolname || ' in ' || r.rolname FROM pg_catalog.pg_auth_members am "
    "JOIN pg_catalog.pg_roles r ON r.oid = am.roleid "
    "JOIN pg_catalog.pg_roles m ON m.oid = am.member "
    "WHERE r.rolname = ANY(:r) AND NOT (m.rolname = ANY(:r)) "
    "AND (am.set_option OR am.inherit_option) ORDER BY 1"
)
_TRANSITION = text("SELECT spa.window_transition(:seq, :target, :epoch)")
_LOGINS = text("SELECT rolname FROM pg_catalog.pg_roles WHERE rolcanlogin AND rolname = ANY(:r)")
_SESSIONS = text(
    "SELECT usename, count(*) FROM pg_catalog.pg_stat_activity "
    "WHERE usename = ANY(:r) GROUP BY usename"
)
_TERMINATE = text(
    "SELECT pg_catalog.pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity "
    "WHERE usename = ANY(:r) AND pid <> pg_catalog.pg_backend_pid()"
)
_TENANTS = text("SELECT id FROM spa.tenant ORDER BY id")
_LIVE = text("SELECT count(*) FROM spa.outbox WHERE lease_until > clock_timestamp()")
_CLEAR = text(
    "UPDATE spa.outbox SET lease_owner = NULL, lease_until = NULL "
    "WHERE lease_owner IS NOT NULL OR lease_until IS NOT NULL"
)
_DENIED = "28000"  # invalid_authorization_specification: NOLOGIN, or no such mapping


class WindowOrderError(Exception):
    """A step's precondition doesn't hold; nothing was changed."""


class Probe(StrEnum):
    """What an attempted login found."""

    DENIED = "DENIED"
    CONNECTED = "CONNECTED"
    FAILED = "FAILED"  # anything else: unknown, so never read as a proof of the fence


@dataclass(frozen=True, slots=True)
class Window:
    """The state row.

    Attributes:
        state (WindowState): The state.
        epoch (UUID | None): The window's epoch; None only before the first window.
        seq (int): Transitions so far.
    """

    state: WindowState
    epoch: UUID | None
    seq: int


async def read(connection: AsyncConnection) -> Window:
    """Read the state row.

    Args:
        connection (AsyncConnection): Any role that may read it.

    Returns:
        Window: The row.
    """
    row = (await connection.execute(_READ)).one()
    return Window(WindowState(row.state), row.epoch, int(row.seq))


async def _enabled(connection: AsyncConnection, roles: Sequence[str]) -> list[str]:
    return sorted((await connection.execute(_LOGINS, {"r": list(roles)})).scalars())


async def _require_fenced(connection: AsyncConnection, roles: Sequence[str], step: str) -> None:
    if enabled := await _enabled(connection, roles):
        raise WindowOrderError(f"{step}: {', '.join(enabled)} can still log in")


async def begin_restore(connection: AsyncConnection, epoch: UUID) -> Window:
    """CLOSED to RESTORING with this window's epoch, or resume it if already there.

    A resume changes nothing: the caller sees RESTORING in its own epoch and carries on
    from the step it reached, never restoring again. By then the startup logins may be
    enabled, and the checkpoint role may be verifying the restore; the API and the
    scanner never are.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, outside a transaction.
        epoch (UUID): The window's epoch (UUID version 7), the same on every re-run.

    Returns:
        Window: The state afterwards.

    Raises:
        WindowOrderError: If a role that must be fenced can log in, or the window is
            RESTORING in another epoch.
    """
    async with connection.begin():
        current = await read(connection)
        if current.state is WindowState.RESTORING:
            if current.epoch != epoch:
                raise WindowOrderError("begin-restore: RESTORING in another epoch")
            await _require_fenced(connection, ("spa_app", "spa_scanner"), "begin-restore")
            return current
        await _require_fenced(connection, (*RUNTIME_LOGINS, CHECKPOINT), "begin-restore")
        await connection.execute(
            _TRANSITION, {"seq": current.seq, "target": WindowState.RESTORING, "epoch": epoch}
        )
        return await read(connection)


async def advance(connection: AsyncConnection, target: WindowState, epoch: UUID) -> Window:
    """Move to OPEN, CLOSING or CLOSED, or do nothing if already there in this epoch.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, outside a transaction.
        target (WindowState): OPEN, CLOSING or CLOSED.
        epoch (UUID): The window's epoch.

    Returns:
        Window: The state afterwards.

    Raises:
        WindowOrderError: If the target's preconditions don't hold.
        ValueError: For RESTORING; use :func:`begin_restore`.
    """
    if target is WindowState.RESTORING:
        raise ValueError("a restore begins with begin_restore")
    async with connection.begin():
        current = await read(connection)
        if current.state is target and current.epoch == epoch:
            return current
        if target is WindowState.OPEN:
            await _require_startup(connection)
        elif target is WindowState.CLOSED:
            await _require_cut(connection)
        await connection.execute(
            _TRANSITION, {"seq": current.seq, "target": target, "epoch": epoch}
        )
        return await read(connection)


async def _require_startup(connection: AsyncConnection) -> None:
    # OPEN is the last state change of the start; the API logs in only after it. The
    # checkpoint role verified the restore, so its cut is checked here too.
    problems = []
    enabled = set(await _enabled(connection, (*RUNTIME_LOGINS, CHECKPOINT)))
    if extra := sorted(enabled - STARTUP_LOGINS):
        problems.append(f"{', '.join(extra)} can still log in")
    if missing := sorted(STARTUP_LOGINS - enabled):
        problems.append(f"{', '.join(missing)} can't log in")
    if sessions := await _sessions(connection, ("spa_app", "spa_scanner", CHECKPOINT)):
        named = ", ".join(f"{r}={n}" for r, n in sorted(sessions.items()))
        problems.append(f"session(s) remain: {named}")
    names = sorted(ROLE_NAMES)
    if left := (await connection.execute(_OUTSIDE_MEMBERS, {"r": names})).scalars().all():
        problems.append(f"temporary membership(s) remain: {', '.join(left)}")
    if problems:
        raise WindowOrderError(f"open: {'; '.join(problems)}")


async def _require_restoring(connection: AsyncConnection, epoch: UUID, step: str) -> None:
    # Held to the end of the caller's transaction: no transition can happen meanwhile.
    await connection.execute(_HOLD)
    current = await read(connection)
    if current.state is not WindowState.RESTORING or current.epoch != epoch:
        raise WindowOrderError(
            f"{step}: only in RESTORING for epoch {epoch}; the window is {current.state}"
        )


async def _require_cut(connection: AsyncConnection) -> None:
    await _require_fenced(connection, RUNTIME_LOGINS, "closed")
    if sessions := await _sessions(connection, RUNTIME_LOGINS):
        named = ", ".join(f"{r}={n}" for r, n in sorted(sessions.items()))
        raise WindowOrderError(f"closed: runtime session(s) remain: {named}")
    if leases := await live_leases_in(connection):
        raise WindowOrderError(f"closed: {leases} live lease(s) remain")


async def _sessions(connection: AsyncConnection, roles: Sequence[str]) -> dict[str, int]:
    rows = await connection.execute(_SESSIONS, {"r": list(roles)})
    return {role: int(count) for role, count in rows if count}


async def set_logins(connection: AsyncConnection, roles: Sequence[str], *, enabled: bool) -> None:
    """Fence (NOLOGIN) or unfence (LOGIN) login roles, as the administrator.

    Args:
        connection (AsyncConnection): The administrator, outside a transaction.
        roles (Sequence[str]): Runtime logins or the checkpoint role.
        enabled (bool): LOGIN when True.

    Raises:
        WindowOrderError: For any other role, or for unfencing the scanner.
    """
    allowed = {*RUNTIME_LOGINS, CHECKPOINT}
    if unknown := sorted(set(roles) - allowed):
        raise WindowOrderError(f"logins: not a window login: {', '.join(unknown)}")
    if enabled and (never := sorted(set(roles) & UNFENCEABLE)):
        raise WindowOrderError(f"logins: {', '.join(never)} stays fenced")
    async with connection.begin():
        for role in roles:
            # Names were checked against the fixed set above.
            await connection.exec_driver_sql(
                f"ALTER ROLE {role} {'LOGIN' if enabled else 'NOLOGIN'}"
            )


async def cut(
    connection: AsyncConnection, roles: Sequence[str], *, wait_seconds: float = CUT_TIMEOUT_SECONDS
) -> dict[str, int]:
    """Fence the roles, end their sessions, and prove none remains.

    Args:
        connection (AsyncConnection): The administrator, outside a transaction.
        roles (Sequence[str]): Runtime logins or the checkpoint role.
        wait_seconds (float): Seconds to wait for terminated sessions to go.

    Returns:
        dict[str, int]: Sessions left per role: all zero.

    Raises:
        WindowOrderError: If a session is still there after the timeout.
    """
    await set_logins(connection, roles, enabled=False)
    deadline = time.monotonic() + wait_seconds
    while True:
        async with connection.begin():
            await connection.execute(_TERMINATE, {"r": list(roles)})
            remaining = await _sessions(connection, roles)
        if not remaining:
            return dict.fromkeys(roles, 0)
        if time.monotonic() >= deadline:
            named = ", ".join(f"{r}={n}" for r, n in sorted(remaining.items()))
            raise WindowOrderError(f"cut: session(s) remain: {named}")
        await asyncio.sleep(0.2)


async def probe_login(target: DatabaseTarget) -> Probe:
    """Try to log in, to prove a fence holds for this identity.

    Args:
        target (DatabaseTarget): The identity's own URL and credentials.

    Returns:
        Probe: DENIED only for an authorization refusal; anything unexpected is FAILED.
    """
    engine = create_async_engine(
        target.url, connect_args=dict(target.connect_args), poolclass=NullPool
    )
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return Probe.CONNECTED
    except DBAPIError as exc:
        state = getattr(exc.orig, "sqlstate", None)
        # Only the fence's own refusal proves it; a host-based rule also answers 28000.
        fenced = state == _DENIED and "is not permitted to log in" in str(exc.orig)
        return Probe.DENIED if fenced else Probe.FAILED
    except Exception:
        return Probe.FAILED
    finally:
        await engine.dispose()


async def _per_tenant(connection: AsyncConnection, statement: TextClause) -> int:
    # The migrator is subject to forced row-level security like everyone else.
    total = 0
    for tenant_id in (await connection.execute(_TENANTS)).scalars().all():
        await context.apply(connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE))
        result = await connection.execute(statement)
        total += int(result.scalar_one() if result.returns_rows else result.rowcount)
    return total


async def live_leases_in(connection: AsyncConnection) -> int:
    """Count live outbox leases in every tenant, inside the caller's transaction.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, inside a transaction.

    Returns:
        int: Leases whose time hasn't run out.
    """
    return await _per_tenant(connection, _LIVE)


async def live_leases(connection: AsyncConnection) -> int:
    """Count live outbox leases in every tenant.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, outside a transaction.

    Returns:
        int: Leases whose time hasn't run out.
    """
    async with connection.begin():
        return await live_leases_in(connection)


async def reconcile(connection: AsyncConnection, epoch: UUID) -> int:
    """Clear every outbox lease, so the next acquisition starts a new generation.

    Restored state only, before access: refused unless the window is RESTORING in this
    epoch, so a live window's leases are never touched. There are no blob upload
    intents or document operations to reconcile in CP1.

    Args:
        connection (AsyncConnection): As ``spa_migrator``, outside a transaction.
        epoch (UUID): The window being started.

    Returns:
        int: Leases cleared.

    Raises:
        WindowOrderError: Outside this epoch's RESTORING; nothing changed.
    """
    async with connection.begin():
        await _require_restoring(connection, epoch, "reconcile")
        return await _per_tenant(connection, _CLEAR)


@asynccontextmanager
async def _holding_restore(engine: AsyncEngine, epoch: UUID) -> AsyncIterator[None]:
    # The window's shared lock, held by one session from the state check through every
    # sweep, so no transition (which takes it exclusive) can commit in between. Session
    # level, so no transaction stays open while the sweeps run on their own connections.
    async with engine.connect() as holder:
        session = await holder.execution_options(isolation_level="AUTOCOMMIT")
        await session.execute(_HOLD_SESSION)
        try:
            current = await read(session)
            if current.state is not WindowState.RESTORING or current.epoch != epoch:
                raise WindowOrderError(
                    f"obligations: only in RESTORING for epoch {epoch}; "
                    f"the window is {current.state}"
                )
            yield
        finally:
            held = await session.scalar(_RELEASE_SESSION)
        if not held:
            raise WindowOrderError("obligations: the window lock was lost during the sweep")


async def apply_obligations(engine: AsyncEngine, directory: Path, epoch: UUID) -> StagingPruned:
    """Apply the restore obligations, before any access, on every restore.

    Staged raw rows past their deadline (or verified) are disposed of exactly as the
    prune job does, judged at restore time, so restoring an older checkpoint changes
    nothing about when rows go. Erasure obligation files aren't produced by anything in
    CP1; any file present is one this code can't apply, so the start refuses.

    Only while the window is RESTORING in this epoch, held so from the check through the
    last sweep: the sweep doesn't ask the gate, so it must never run against a live
    window.

    Args:
        engine (AsyncEngine): As ``spa_migrator``.
        directory (Path): The obligation files downloaded for this restore.
        epoch (UUID): The window being started.

    Returns:
        StagingPruned: The last sweep, with nothing overdue.

    Raises:
        WindowOrderError: Outside this epoch's RESTORING, for an obligation file, or
            staging still overdue or failing after the bounded number of sweeps.
    """
    async with _holding_restore(engine, epoch):
        names = await asyncio.to_thread(lambda: sorted(p.name for p in directory.iterdir()))
        if pending := names:
            raise WindowOrderError(f"obligations: can't apply {pending[0]}; start refused")
        # The gate is never asked: sweep() is the restore's own path.
        store = PostgresStagingStore(engine)
        pruner = StagingPruner(store, Gate(UnconfiguredWindow(), RunMode.NORMAL))
        for _ in range(OBLIGATION_RUNS):
            result = await pruner.sweep()
            if not result.overdue and not result.failed:
                return result
    raise WindowOrderError(
        f"obligations: {result.overdue} manifest(s) overdue, {result.failed} failed"
    )


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m spa.db.window")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("state")
    begin = steps.add_parser("begin-restore")
    begin.add_argument("--epoch", type=UUID, required=True)
    move = steps.add_parser("advance")
    move.add_argument("--to", choices=["OPEN", "CLOSING", "CLOSED"], required=True)
    move.add_argument("--epoch", type=UUID, required=True)
    logins = steps.add_parser("logins")
    switch = logins.add_mutually_exclusive_group(required=True)
    switch.add_argument("--enable", nargs="+")
    switch.add_argument("--disable", nargs="+")
    cutting = steps.add_parser("cut")
    cutting.add_argument("roles", nargs="+")
    steps.add_parser("leases")
    reconciling = steps.add_parser("reconcile")
    reconciling.add_argument("--epoch", type=UUID, required=True)
    obligations = steps.add_parser("obligations")
    obligations.add_argument("--dir", type=Path, required=True)
    obligations.add_argument("--epoch", type=UUID, required=True)
    steps.add_parser("probe-login")
    return parser.parse_args(argv)


async def _connected(
    settings: MigratorSettings | ProvisionSettings, args: argparse.Namespace
) -> str:
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url,
            connect_args=dict(target.connect_args),
            poolclass=NullPool,
            hide_parameters=True,
        )
        try:
            if args.step == "obligations":
                result = await apply_obligations(engine, args.dir, args.epoch)
                return f"obligations applied: staging rows={result.rows} overdue={result.overdue}"
            async with engine.connect() as connection:
                return await _step(connection, args)
        finally:
            await engine.dispose()


async def _step(connection: AsyncConnection, args: argparse.Namespace) -> str:
    if args.step == "state":
        async with connection.begin():
            w = await read(connection)
    elif args.step == "begin-restore":
        async with connection.begin():
            before = await read(connection)
        w = await begin_restore(connection, args.epoch)
        # The workflow restores only on a fresh start, never on a resume.
        resumed = " (resumed)" if before.state is WindowState.RESTORING else ""
        return f"window {w.state} epoch={w.epoch} seq={w.seq}{resumed}"
    elif args.step == "advance":
        w = await advance(connection, WindowState(args.to), args.epoch)
    elif args.step == "logins":
        roles = args.enable or args.disable
        await set_logins(connection, roles, enabled=bool(args.enable))
        return f"logins {'enabled' if args.enable else 'fenced'}: {' '.join(roles)}"
    elif args.step == "cut":
        await cut(connection, args.roles)
        return f"cut: {' '.join(args.roles)} fenced, zero sessions"
    elif args.step == "leases":
        if count := await live_leases(connection):
            raise WindowOrderError(f"leases: {count} live lease(s)")
        return "leases: none live"
    else:
        return f"reconciled: {await reconcile(connection, args.epoch)} lease(s) cleared"
    return f"window {w.state} epoch={w.epoch} seq={w.seq}"


async def _probe() -> int:
    settings = ProbeSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        result = await probe_login(target)
    print(f"probe-login: {result}")
    return {Probe.DENIED: 0, Probe.CONNECTED: 1, Probe.FAILED: 3}[result]


def main(argv: list[str] | None = None) -> int:
    """Run one step.

    Args:
        argv (list[str] | None): The step and its arguments; defaults to the process's.

    Returns:
        int: 0 when the step held; 1 when refused (or, for ``probe-login``, when the
            login succeeded); 2 on bad arguments; 3 when a probe failed for another
            reason, which proves nothing.
    """
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.step == "probe-login":
        return asyncio.run(_probe())
    admin = args.step in ("logins", "cut")
    settings = ProvisionSettings() if admin else MigratorSettings()
    try:
        print(asyncio.run(_connected(settings, args)))
    except WindowOrderError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
