"""What the hosted campaign reads back as the worker: each month's real completion.

Every read selects one tenant as the service, so row-level security bounds it to that
tenant. Nothing here writes.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.db.source_scope import use_tenant

SOURCE = "leeds-spending"

# The month's current version (the view the product reads), and how far it got.
_CURRENT = text(
    "SELECT m.id, m.adapter_version, v.state, m.verified_at IS NOT NULL AS verified, "
    "m.rows_normalized, m.rows_rejected, "
    "EXISTS (SELECT 1 FROM spa.supplier_resolution r "
    "        WHERE r.tenant_id = m.tenant_id AND r.manifest_id = m.id) AS resolved, "
    "EXISTS (SELECT 1 FROM spa.duplicate_current_run c "
    "        WHERE c.tenant_id = m.tenant_id AND c.manifest_id = m.id) AS detected "
    "FROM spa.month_current_version v JOIN spa.source_manifest m "
    "ON m.tenant_id = v.tenant_id AND m.id = v.manifest_id "
    "WHERE v.tenant_id = :tenant AND v.source = :source AND v.period = :period"
)
_FOREIGN = text(
    "SELECT count(*) FROM spa.source_manifest WHERE tenant_id = :tenant AND source = :source "
    "AND period = :period AND adapter_version <> :adapter"
)
# Anything in the tenant's history that the synthetic adapter didn't stage.
_PROVENANCE = text(
    "SELECT count(*) FROM spa.source_manifest "
    "WHERE tenant_id = :tenant AND adapter_version <> :adapter"
)
_PAYMENTS = text(
    "SELECT count(*) FROM spa.payment WHERE tenant_id = :tenant AND manifest_id = ANY(:manifests)"
)
# Each current pair once: both payments' supplier names and whether the amounts match.
_PAIRS = text(
    "SELECT DISTINCT f.earlier_payment_id, f.later_payment_id, e.supplier_name, l.supplier_name, "
    "e.amount = l.amount FROM spa.duplicate_current_flag f "
    "JOIN spa.payment e ON e.tenant_id = f.tenant_id AND e.id = f.earlier_payment_id "
    "JOIN spa.payment l ON l.tenant_id = f.tenant_id AND l.id = f.later_payment_id "
    "WHERE f.tenant_id = :tenant"
)
# A current flag whose endpoint isn't one of this tenant's payments.
_FOREIGN_ENDPOINTS = text(
    "SELECT count(*) FROM spa.duplicate_current_flag f WHERE f.tenant_id = :tenant AND ("
    "NOT EXISTS (SELECT 1 FROM spa.payment p "
    "            WHERE p.tenant_id = f.tenant_id AND p.id = f.earlier_payment_id) "
    "OR NOT EXISTS (SELECT 1 FROM spa.payment p "
    "               WHERE p.tenant_id = f.tenant_id AND p.id = f.later_payment_id))"
)
# The latest build, sealed or not.
_LATEST_BUILD = text(
    "SELECT EXISTS (SELECT 1 FROM spa.case_build_seal s "
    "               WHERE s.tenant_id = b.tenant_id AND s.build_id = b.id) "
    "FROM spa.case_build b WHERE b.tenant_id = :tenant ORDER BY b.generation DESC LIMIT 1"
)
_DECIDABLE = text(
    "SELECT count(*) FROM spa.review_case WHERE tenant_id = :tenant "
    "AND status = 'REVIEW_REQUIRED' AND superseded_by IS NULL"
)
_SCOPES = text(
    "SELECT run_id, period FROM spa.duplicate_run_slot WHERE tenant_id = :tenant "
    "AND run_id = ANY(:runs) ORDER BY run_id, period"
)


@dataclass(frozen=True, slots=True)
class MonthState:
    """A month's current version and how far it got.

    Attributes:
        manifest_id (UUID): The current (highest) version.
        adapter_version (str): The adapter that staged it.
        state (str): ``CURRENT``, ``PENDING`` (staged, not normalized) or ``UNAVAILABLE``.
        verified (bool): Normalized and reconciled.
        rows_normalized (int | None): Payments normalized.
        rows_rejected (int | None): Records rejected.
        resolved (bool): Supplier resolution published.
        detected (bool): A sealed duplicate run exists for it.
    """

    manifest_id: UUID
    adapter_version: str
    state: str
    verified: bool
    rows_normalized: int | None
    rows_rejected: int | None
    resolved: bool
    detected: bool


@dataclass(frozen=True, slots=True)
class Readback:
    """The tenant's campaign results, as stored.

    Attributes:
        months (dict[date, MonthState | None]): Each month's current version, if any.
        payments (int): Payments of those versions.
        pairs (list[tuple[str | None, str | None, bool]]): Each current flagged pair once:
            the earlier and later payments' supplier names, and whether the amounts match.
        foreign_endpoints (int): Current flags with an endpoint outside the tenant's payments.
        sealed_build (bool): The latest case build is sealed.
        decidable (int): Live cases ready for review.
    """

    months: dict[date, MonthState | None]
    payments: int
    pairs: list[tuple[str | None, str | None, bool]]
    foreign_endpoints: int
    sealed_build: bool
    decidable: int


class PostgresCampaignStore:
    """The campaign's reads, one tenant per transaction."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Use the worker's engine.

        Args:
            engine (AsyncEngine): The worker's engine.
        """
        self._engine = engine

    async def _month(
        self, connection: AsyncConnection, tenant: UUID, period: date
    ) -> MonthState | None:
        params = {"tenant": tenant, "source": SOURCE, "period": period}
        row = (await connection.execute(_CURRENT, params)).one_or_none()
        return None if row is None else MonthState(*row)

    async def current(self, tenant: UUID, period: date) -> MonthState | None:
        """The month's current version.

        Args:
            tenant (UUID): The tenant.
            period (date): First day of the month.

        Returns:
            MonthState | None: Its state, or None if nothing was staged.
        """
        async with self._engine.begin() as connection:
            await use_tenant(connection, tenant)
            return await self._month(connection, tenant, period)

    async def foreign(self, tenant: UUID, period: date, adapter: str) -> int:
        """Versions of the month staged by any other adapter.

        Args:
            tenant (UUID): The tenant.
            period (date): First day of the month.
            adapter (str): The adapter allowed.

        Returns:
            int: How many.
        """
        params = {"tenant": tenant, "source": SOURCE, "period": period, "adapter": adapter}
        async with self._engine.begin() as connection:
            await use_tenant(connection, tenant)
            return int((await connection.execute(_FOREIGN, params)).scalar_one())

    async def provenance(self, tenant: UUID, adapter: str) -> int:
        """Versions anywhere in the tenant's history staged by any other adapter.

        Args:
            tenant (UUID): The tenant.
            adapter (str): The adapter allowed.

        Returns:
            int: How many.
        """
        async with self._engine.begin() as connection:
            await use_tenant(connection, tenant)
            found = await connection.execute(_PROVENANCE, {"tenant": tenant, "adapter": adapter})
            return int(found.scalar_one())

    async def readback(self, tenant: UUID, periods: Sequence[date]) -> Readback:
        """Everything the campaign must have produced for the tenant.

        Args:
            tenant (UUID): The tenant.
            periods (Sequence[date]): The campaign's months.

        Returns:
            Readback: What is stored.
        """
        async with self._engine.begin() as connection:
            await use_tenant(connection, tenant)
            months = {p: await self._month(connection, tenant, p) for p in periods}
            manifests = [m.manifest_id for m in months.values() if m is not None]
            params = {"tenant": tenant}
            payments = await connection.execute(_PAYMENTS, {**params, "manifests": manifests})
            pairs = [tuple(row[2:]) for row in await connection.execute(_PAIRS, params)]
            foreign = (await connection.execute(_FOREIGN_ENDPOINTS, params)).scalar_one()
            sealed = (await connection.execute(_LATEST_BUILD, params)).scalar_one_or_none()
            decidable = (await connection.execute(_DECIDABLE, params)).scalar_one()
        return Readback(
            months, int(payments.scalar_one()), pairs, int(foreign), bool(sealed), int(decidable)
        )

    async def scopes(self, tenant: UUID, runs: Sequence[UUID]) -> dict[UUID, list[date]]:
        """The periods each duplicate run read.

        Args:
            tenant (UUID): The tenant.
            runs (Sequence[UUID]): The runs.

        Returns:
            dict[UUID, list[date]]: Each run's read slots, in period order.
        """
        found: dict[UUID, list[date]] = {run: [] for run in runs}
        async with self._engine.begin() as connection:
            await use_tenant(connection, tenant)
            for run, period in await connection.execute(
                _SCOPES, {"tenant": tenant, "runs": list(runs)}
            ):
                found[run].append(period)
        return found
