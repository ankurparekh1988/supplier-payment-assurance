"""PostgreSQL store for duplicate detection, as the worker.

Short transactions (2 s per statement and lock wait, 10 s overall), each under the
tenant's service context. Version reads follow the per-version contract (R49): an
explicit tenant and one pinned manifest, two statements, reconciled exactly before any
row is kept. Publication takes every snapshot slot's period lock in canonical order (the
same locks ingest and normalize take, one at a time, so no cycle), rechecks the snapshot,
then writes the run, slots, reversal rows, flags and the seal; the database recomputes
everything at the seal and writes the one audit event.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.duplicates import (
    Evidence,
    Published,
    StalePinsError,
    VersionNotFoundError,
    VersionRead,
)
from spa.app.ingest import CommitUnknownError, TenantInactiveError
from spa.db.outbox import bounded
from spa.db.source_scope import lock_period, require_active, use_tenant
from spa.db.statistics import require_statistics
from spa.domain import duplicates as dup
from spa.domain.duplicates import COUNTS

BATCH: Final = 2_000
"""Flags or reversal rows per insert statement."""
KEY_BATCH: Final = 10_000

_TARGET = text("SELECT source, period FROM spa.source_manifest WHERE tenant_id = :t AND id = :id")
# One full-key probe per slot; absent months come back with no manifest.
_SNAPSHOT = text(
    "SELECT g.period, c.manifest_id, c.version_state, c.resolved, x.rule_fingerprint "
    "FROM unnest(CAST(:periods AS date[])) AS g (period) "
    "LEFT JOIN LATERAL (SELECT c.manifest_id, c.version_state, c.resolved "
    "  FROM spa.month_supplier_coverage c WHERE c.tenant_id = :t AND c.source = :s "
    "  AND c.period = g.period LIMIT 1) c ON true "
    "LEFT JOIN LATERAL (SELECT x.rule_fingerprint FROM spa.supplier_resolution x "
    "  WHERE x.tenant_id = :t AND x.manifest_id = c.manifest_id "
    "  AND x.rule_version = 'name-norm/1' LIMIT 1) x ON true "
    "ORDER BY g.period"
)
_RESOLUTION = text(
    "SELECT payment_id, supplier_status, resolution_state, supplier_id FROM spa.payment_supplier "
    "WHERE tenant_id = :t AND manifest_id = :m"
)
_PAYMENTS = text(
    "SELECT id, period, record_number, payment_date, amount, reference, expense_type "
    "FROM spa.payment WHERE tenant_id = :t AND manifest_id = :m"
)
_NORMALIZED = text(
    "SELECT rows_normalized FROM spa.source_manifest WHERE tenant_id = :t AND id = :m"
)
_KEYS = text(
    "SELECT id, origin_key FROM spa.supplier "
    "WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[]))"
)
_PUBLISHED = text(
    "SELECT r.id, r.evidence_digest, s.evidence_digest AS sealed, "
    + ", ".join(f"r.{c}" for c in COUNTS)
    + " FROM spa.duplicate_run r LEFT JOIN spa.duplicate_run_seal s "
    "ON s.tenant_id = r.tenant_id AND s.run_id = r.id "
    "WHERE r.tenant_id = :t AND r.source = :s AND r.manifest_id = :m "
    "AND r.rule_fingerprint = :fp AND r.snapshot_digest = :d"
)
_INSERT_RUN = text(
    "INSERT INTO spa.duplicate_run (tenant_id, id, source, period, manifest_id, rule_version, "
    "rule_fingerprint, reference_semantics, a_back, a_fwd, back_days, fwd_days, "
    "caps_fingerprint, snapshot_digest, evidence_digest, "
    + ", ".join(COUNTS)
    + ") VALUES (:t, :id, :s, :period, :m, :rule, :fp, :semantics, :a_back, :a_fwd, :back, "
    ":fwd, :caps, :snapshot, :evidence, "
    + ", ".join(f":{c}" for c in COUNTS)
    + ") ON CONFLICT (tenant_id, source, manifest_id, rule_fingerprint, snapshot_digest) "
    "DO NOTHING RETURNING id"
)
_INSERT_SLOTS = text(
    "INSERT INTO spa.duplicate_run_slot (tenant_id, run_id, source, period, state, manifest_id, "
    "rule_version, rule_fingerprint) SELECT :t, :run, :s, u.p, u.st, u.m, u.rv, u.fp "
    "FROM unnest(CAST(:periods AS date[]), CAST(:states AS text[]), CAST(:manifests AS uuid[]), "
    "CAST(:rules AS text[]), CAST(:fps AS text[])) AS u (p, st, m, rv, fp)"
)
_INSERT_REVERSALS = text(
    "INSERT INTO spa.duplicate_reversal (tenant_id, run_id, payment_id, status, strong_count, "
    "possible_count, credit_payment_id) SELECT :t, :run, u.p, u.st, u.s, u.w, u.c "
    "FROM unnest(CAST(:payments AS uuid[]), CAST(:statuses AS text[]), "
    "CAST(:strong AS integer[]), CAST(:possible AS integer[]), CAST(:credits AS uuid[])) "
    "AS u (p, st, s, w, c)"
)
_FLAG_COLUMNS = (
    ("pair_key", "text"), ("rule", "text"), ("earlier_payment_id", "uuid"),
    ("later_payment_id", "uuid"), ("earlier_manifest_id", "uuid"), ("later_manifest_id", "uuid"),
    ("earlier_supplier_id", "uuid"), ("later_supplier_id", "uuid"), ("amount", "numeric"),
    ("day_gap", "integer"), ("reference_relation", "text"), ("expense_relation", "text"),
    ("reversal_status", "text"), ("credit_payment_id", "uuid"), ("gap_boundary", "boolean"),
    ("unaligned", "boolean"), ("severity", "text"), ("disposition", "text"),
)  # fmt: skip
_INSERT_FLAGS = text(
    "INSERT INTO spa.duplicate_flag (tenant_id, run_id, "
    + ", ".join(c for c, _ in _FLAG_COLUMNS)
    + ", restricted_class) SELECT :t, :run, "
    + ", ".join(f"u.c{i}" for i in range(len(_FLAG_COLUMNS)))
    + ", 'STANDARD' FROM unnest("
    + ", ".join(f"CAST(:c{i} AS {t}[])" for i, (_, t) in enumerate(_FLAG_COLUMNS))
    + ") AS u ("
    + ", ".join(f"c{i}" for i in range(len(_FLAG_COLUMNS)))
    + ")"
)
_SEAL = text(
    "INSERT INTO spa.duplicate_run_seal (tenant_id, run_id, evidence_digest, flags, "
    "reversal_rows) VALUES (:t, :run, :evidence, :flags, :reversal_rows)"
)
# Current resolved versions of approved sources without a current run, oldest first.
_BACKLOG = text(
    "SELECT c.manifest_id, c.period FROM spa.month_supplier_coverage c "
    "WHERE c.tenant_id = :t AND c.source = ANY(CAST(:sources AS text[])) "
    "AND c.version_state = 'CURRENT' AND c.resolved "
    "AND c.period >= coalesce(CAST(:start AS date), '-infinity'::date) "
    "AND NOT EXISTS (SELECT 1 FROM spa.duplicate_current_run r "
    "WHERE r.tenant_id = c.tenant_id AND r.manifest_id = c.manifest_id) "
    "ORDER BY c.period, c.source LIMIT :limit"
)


def _state(version_state: str | None, resolved: bool | None) -> dup.SlotState:
    if version_state is None:
        return dup.SlotState.ABSENT
    if version_state == "CURRENT":
        return dup.SlotState.CURRENT_RESOLVED if resolved else dup.SlotState.CURRENT_UNRESOLVED
    return dup.SlotState(version_state)


async def _snapshot(
    connection: AsyncConnection, tenant_id: UUID, source: str, periods: Sequence[date]
) -> list[dup.Slot]:
    rows = await connection.execute(
        _SNAPSHOT, {"t": tenant_id, "s": source, "periods": list(periods)}
    )
    slots = []
    for r in rows:
        state = _state(r.version_state, r.resolved)
        resolved = state is dup.SlotState.CURRENT_RESOLVED
        slots.append(
            dup.Slot(
                r.period,
                state,
                r.manifest_id,
                "name-norm/1" if resolved else None,
                r.rule_fingerprint if resolved else None,
            )
        )
    return slots


class PostgresDuplicateStore:
    """The worker's duplicate-detection transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    async def target(self, tenant_id: UUID, manifest_id: UUID) -> tuple[str, date]:
        """Return a version's source and period.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.

        Returns:
            tuple[str, date]: Its source key and period.

        Raises:
            VersionNotFoundError: No such version in this tenant.
            TenantInactiveError: The tenant isn't ACTIVE.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            row = (await connection.execute(_TARGET, {"t": tenant_id, "id": manifest_id})).first()
        if row is None:
            raise VersionNotFoundError
        return row.source, row.period

    async def snapshot(
        self, tenant_id: UUID, source: str, periods: Sequence[date]
    ) -> list[dup.Slot]:
        """Return every slot's current state, absent months included.

        Args:
            tenant_id (UUID): The tenant.
            source (str): The source key.
            periods (Sequence[date]): The read scope's months.

        Returns:
            list[dup.Slot]: One per period, oldest first.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            return await _snapshot(connection, tenant_id, source, periods)

    async def read_version(
        self, tenant_id: UUID, manifest_id: UUID, amounts: frozenset[Decimal] | None
    ) -> VersionRead:
        """Read one pinned current version, reconcile it, and keep what can match.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): A current resolved version.
            amounts (frozenset[Decimal] | None): Keep only positives of these amounts and
                credits of their negatives; None keeps every resolved non-zero row.

        Returns:
            VersionRead: The kept rows.

        Raises:
            StalePinsError: The id sets, the count or the states don't reconcile (the
                version stopped being current, or isn't resolved).
            TenantInactiveError: The tenant isn't ACTIVE.
        """
        key = {"t": tenant_id, "m": manifest_id}
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            resolution = (await connection.execute(_RESOLUTION, key)).all()
            payments = (await connection.execute(_PAYMENTS, key)).all()
            normalized = (await connection.execute(_NORMALIZED, key)).scalar()
        by_id = {p.id: p for p in payments}
        ids = {r.payment_id for r in resolution}
        if ids != set(by_id) or len(ids) != normalized or len(resolution) != len(ids):
            raise StalePinsError
        rows = []
        for r in resolution:
            if r.supplier_status == "NAMED" and r.resolution_state not in ("RESOLVED", "EXCLUDED"):
                raise StalePinsError
            if r.resolution_state != "RESOLVED":
                continue
            p = by_id[r.payment_id]
            amount = p.amount
            # A credit can only reverse a target payment of its magnitude.
            if amount == 0 or (amounts is not None and abs(amount) not in amounts):
                continue
            rows.append(
                dup.Row(
                    p.id, manifest_id, p.period, p.record_number, p.payment_date, amount,
                    p.reference, p.expense_type, r.supplier_id,
                )
            )  # fmt: skip
        return VersionRead(tuple(rows))

    async def keys(self, tenant_id: UUID, suppliers: Sequence[UUID]) -> dict[UUID, str]:
        """Return each supplier's ``name-norm/1`` key, in bounded batches.

        Args:
            tenant_id (UUID): The tenant.
            suppliers (Sequence[UUID]): Supplier ids.

        Returns:
            dict[UUID, str]: Keys by supplier.
        """
        out: dict[UUID, str] = {}
        for start in range(0, len(suppliers), KEY_BATCH):
            chunk = list(suppliers[start : start + KEY_BATCH])
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                for r in await connection.execute(_KEYS, {"t": tenant_id, "ids": chunk}):
                    out[r.id] = r.origin_key
        return out

    async def publish(self, tenant_id: UUID, evidence: Evidence) -> float | None:
        """Write and seal one run under the slots' period locks.

        Args:
            tenant_id (UUID): The tenant.
            evidence (Evidence): The run.

        Returns:
            float | None: The lock hold in seconds (first lock to commit), or None when a
            run with this identity already existed (nothing written).

        Raises:
            StalePinsError: The snapshot changed (rolled back).
            TenantInactiveError: The tenant isn't ACTIVE (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """
        locked: list[float] = []

        async def work(connection: AsyncConnection) -> bool:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            source = evidence.target.policy.source
            locked.append(time.perf_counter())
            for slot in evidence.slots:  # oldest first: canonical order
                await lock_period(connection, tenant_id, source, slot.period)
            periods = [s.period for s in evidence.slots]
            if tuple(await _snapshot(connection, tenant_id, source, periods)) != evidence.slots:
                raise StalePinsError
            # After the period locks and the pinned snapshot, before the run's first row.
            await require_statistics(connection, "detect")
            return await _write(connection, tenant_id, evidence)

        created = await _atomic(self._engine, work)
        return time.perf_counter() - locked[0] if created else None

    async def published(
        self, tenant_id: UUID, source: str, manifest_id: UUID, fingerprint: str, snapshot: str
    ) -> Published | None:
        """Return the committed run with this identity, if any.

        Args:
            tenant_id (UUID): The tenant.
            source (str): The source key.
            manifest_id (UUID): The target version.
            fingerprint (str): The rule fingerprint.
            snapshot (str): The snapshot digest.

        Returns:
            Published | None: Its digests and counts.
        """
        params = {"t": tenant_id, "s": source, "m": manifest_id, "fp": fingerprint, "d": snapshot}
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            row = (await connection.execute(_PUBLISHED, params)).first()
        if row is None:
            return None
        return Published(
            row.id, row.evidence_digest, row.sealed, tuple(getattr(row, c) for c in COUNTS)
        )

    async def backlog(
        self, tenant_id: UUID, sources: Sequence[str], start: date | None, limit: int
    ) -> list[tuple[UUID, date]]:
        """Return current resolved versions without a current run, oldest period first.

        Args:
            tenant_id (UUID): The tenant.
            sources (Sequence[str]): Approved sources.
            start (date | None): The earliest period.
            limit (int): At most this many.

        Returns:
            list[tuple[UUID, date]]: Manifest ids and periods.
        """
        params = {"t": tenant_id, "sources": list(sources), "start": start, "limit": limit}
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            return [(r.manifest_id, r.period) for r in await connection.execute(_BACKLOG, params)]


async def _atomic[T](engine: AsyncEngine, work: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    # One bounded transaction; an error once the commit has begun leaves it unknown.
    committing = False
    try:
        async with bounded(engine) as connection:
            done = await work(connection)
            committing = True  # leaving the block commits
    except (StalePinsError, TenantInactiveError):
        raise
    except Exception as exc:
        if committing:
            raise CommitUnknownError from exc
        raise
    return done


async def _write(connection: AsyncConnection, tenant_id: UUID, evidence: Evidence) -> bool:
    if not await insert_run(connection, tenant_id, evidence):
        return False
    await insert_evidence(connection, tenant_id, evidence)
    await seal(connection, tenant_id, evidence)
    return True


async def insert_run(connection: AsyncConnection, tenant_id: UUID, evidence: Evidence) -> bool:
    """Insert the run row; False when a run with its identity already exists.

    Args:
        connection (AsyncConnection): The publication transaction.
        tenant_id (UUID): The tenant.
        evidence (Evidence): The run.

    Returns:
        bool: True if inserted.
    """
    target = evidence.target
    policy = target.policy
    run: dict[str, Any] = {
        "t": tenant_id, "id": evidence.run_id, "s": policy.source, "period": target.period,
        "m": target.manifest_id, "rule": dup.RULE_VERSION, "fp": evidence.fingerprint,
        "semantics": policy.semantics.value, "a_back": policy.a_back, "a_fwd": policy.a_fwd,
        "back": policy.a_fwd + policy.a_back + max(dup.back_window(policy), dup.N_REV),
        "fwd": policy.a_fwd + dup.N_REV + policy.a_back, "caps": evidence.caps_fingerprint,
        "snapshot": evidence.snapshot_digest, "evidence": evidence.evidence_digest,
        **dict(zip(COUNTS, evidence.counts, strict=True)),
    }  # fmt: skip
    return (await connection.execute(_INSERT_RUN, run)).first() is not None


async def insert_evidence(connection: AsyncConnection, tenant_id: UUID, evidence: Evidence) -> None:
    """Insert the run's slots, reversal rows and flags, in bounded batches.

    Args:
        connection (AsyncConnection): The publication transaction.
        tenant_id (UUID): The tenant.
        evidence (Evidence): The run.
    """
    policy = evidence.target.policy
    base = {"t": tenant_id, "run": evidence.run_id}
    slots = evidence.slots
    await connection.execute(
        _INSERT_SLOTS,
        {
            **base,
            "s": policy.source,
            "periods": [s.period for s in slots],
            "states": [s.state.value for s in slots],
            "manifests": [s.manifest_id for s in slots],
            "rules": [s.rule_version for s in slots],
            "fps": [s.rule_fingerprint for s in slots],
        },
    )
    reversals = evidence.detection.reversals
    for start in range(0, len(reversals), BATCH):
        chunk = reversals[start : start + BATCH]
        await connection.execute(
            _INSERT_REVERSALS,
            {
                **base,
                "payments": [r.payment.id for r in chunk],
                "statuses": [r.status.value for r in chunk],
                "strong": [r.strong for r in chunk],
                "possible": [r.possible for r in chunk],
                "credits": [r.credit_id for r in chunk],
            },
        )
    flags = evidence.detection.flags
    for start in range(0, len(flags), BATCH):
        values = [dup.flag_values(f) for f in flags[start : start + BATCH]]
        columns = {f"c{i}": [v[i] for v in values] for i in range(len(_FLAG_COLUMNS))}
        await connection.execute(_INSERT_FLAGS, {**base, **columns})


async def seal(connection: AsyncConnection, tenant_id: UUID, evidence: Evidence) -> None:
    """Insert the seal: the database proves the run and writes its audit event.

    Args:
        connection (AsyncConnection): The publication transaction.
        tenant_id (UUID): The tenant.
        evidence (Evidence): The run.
    """
    base = {"t": tenant_id, "run": evidence.run_id}
    detection = evidence.detection
    await connection.execute(
        _SEAL,
        {
            **base,
            "evidence": evidence.evidence_digest,
            "flags": len(detection.flags),
            "reversal_rows": len(detection.reversals),
        },
    )
