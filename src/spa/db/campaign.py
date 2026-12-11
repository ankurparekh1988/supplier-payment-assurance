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

_CURRENT = text(
    "SELECT m.id, m.adapter_version, m.status, m.verified_at IS NOT NULL AS verified, "
    "m.rows_normalized, m.rows_rejected, "
    "EXISTS (SELECT 1 FROM spa.supplier_resolution r "
    "        WHERE r.tenant_id = m.tenant_id AND r.manifest_id = m.id) AS resolved, "
    "EXISTS (SELECT 1 FROM spa.duplicate_run d JOIN spa.duplicate_run_seal s "
    "        ON s.tenant_id = d.tenant_id AND s.run_id = d.id "
    "        WHERE d.tenant_id = m.tenant_id AND d.manifest_id = m.id) AS detected "
    "FROM spa.source_manifest m WHERE m.tenant_id = :tenant AND m.source = :source "
    "AND m.period = :period ORDER BY m.version DESC LIMIT 1"
)
_FOREIGN = text(
    "SELECT count(*) FROM spa.source_manifest WHERE tenant_id = :tenant AND source = :source "
    "AND period = :period AND adapter_version <> :adapter"
)
_PAYMENTS = text(
    "SELECT count(*) FROM spa.payment WHERE tenant_id = :tenant AND manifest_id = ANY(:manifests)"
)
_PAIRS = text(
    "SELECT count(*) FROM (SELECT DISTINCT earlier_payment_id, later_payment_id "
    "FROM spa.duplicate_flag WHERE tenant_id = :tenant) p"
)
# A flag whose endpoint isn't one of this tenant's payments.
_FOREIGN_ENDPOINTS = text(
    "SELECT count(*) FROM spa.duplicate_flag f WHERE f.tenant_id = :tenant AND NOT EXISTS ("
    "SELECT 1 FROM spa.payment p WHERE p.tenant_id = f.tenant_id AND p.id = f.earlier_payment_id) "
    "OR f.tenant_id = :tenant AND NOT EXISTS ("
    "SELECT 1 FROM spa.payment p WHERE p.tenant_id = f.tenant_id AND p.id = f.later_payment_id)"
)
_SEALED_BUILD = text("SELECT EXISTS (SELECT 1 FROM spa.case_build_seal WHERE tenant_id = :tenant)")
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
        status (str): ``STAGED``, ``VERIFIED`` or ``RAW_DELETED``.
        verified (bool): Normalized and reconciled.
        rows_normalized (int | None): Payments normalized.
        rows_rejected (int | None): Records rejected.
        resolved (bool): Supplier resolution published.
        detected (bool): A sealed duplicate run exists for it.
    """

    manifest_id: UUID
    adapter_version: str
    status: str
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
        pairs (int): Distinct flagged pairs.
        foreign_endpoints (int): Flags with an endpoint outside the tenant's payments.
        sealed_build (bool): A case build is sealed.
    """

    months: dict[date, MonthState | None]
    payments: int
    pairs: int
    foreign_endpoints: int
    sealed_build: bool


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
            payments = (
                await connection.execute(_PAYMENTS, {**params, "manifests": manifests})
            ).scalar_one()
            pairs = (await connection.execute(_PAIRS, params)).scalar_one()
            foreign = (await connection.execute(_FOREIGN_ENDPOINTS, params)).scalar_one()
            sealed = (await connection.execute(_SEALED_BUILD, params)).scalar_one()
        return Readback(months, int(payments), int(pairs), int(foreign), bool(sealed))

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
