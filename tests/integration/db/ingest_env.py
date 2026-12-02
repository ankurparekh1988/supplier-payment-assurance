"""Shared setup for the ingestion tests: a migrated database and the real worker login."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.councils.leeds import SPEC
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.app.ingest import Download, IngestFailedError, Ingestor, NotModified, Observation
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.normalize import Normalizer
from spa.db import context
from spa.db.ingest import PostgresIngestStore, PostgresStagingStore
from spa.db.normalize import PostgresNormalizeStore
from tests.integration.db.support import (
    Cluster,
    connect,
    migrate,
    provision_database,
    recreate_database,
    run,
)

DATABASE = "spa_ingest_it"
TENANT_A = UUID("00000000-0000-4000-8000-0000000007a1")
TENANT_B = UUID("00000000-0000-4000-8000-0000000007b1")
TENANT_S = UUID("00000000-0000-4000-8000-0000000007c1")  # suspended
SEPTEMBER = date(2026, 9, 1)
AUGUST = date(2026, 8, 1)
URL = "https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv"


async def _seed(cluster: Cluster) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for tenant, status in ((TENANT_A, "ACTIVE"), (TENANT_B, "ACTIVE"), (TENANT_S, "SUSPENDED")):
            await admin.execute(
                text("INSERT INTO spa.tenant (id, status) VALUES (:t, :s)"),
                {"t": tenant, "s": status},
            )


@pytest.fixture(scope="module")
def ingest_db(cluster: Cluster) -> Iterator[str]:
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    result = migrate(cluster, "upgrade", "head", database=DATABASE)
    assert result.returncode == 0, result.stderr
    run(_seed(cluster))
    yield DATABASE


def download(
    body: bytes, url: str = URL, etag: str | None = '"v1"', effective: str | None = None
) -> Download:
    return Download(
        "September 2026",
        url,
        effective or url,
        body,
        hashlib.sha256(body).hexdigest(),
        etag,
        None,
        datetime.now(UTC),
    )


@dataclass
class ScriptedSource:
    """Returns prepared results in order; records what it was offered."""

    results: list[Download | NotModified | IngestFailedError]
    offered: list[Observation | None] = field(default_factory=list)
    spec = SPEC

    async def fetch(self, period: date, conditional: Observation | None) -> Download | NotModified:
        self.offered.append(conditional)
        result = self.results.pop(0)
        if isinstance(result, IngestFailedError):
            raise result
        return result


@dataclass
class Env:
    cluster: Cluster
    worker: AsyncEngine

    def store(self) -> PostgresIngestStore:
        return PostgresIngestStore(self.worker)

    def staging(self) -> PostgresStagingStore:
        return PostgresStagingStore(self.worker)

    def ingestor(self, *results: Download | NotModified | IngestFailedError) -> Ingestor:
        return Ingestor(
            ScriptedSource(list(results)), self.store(), Gate(LocalOpenWindow(), RunMode.NORMAL)
        )

    def normalizer(self, markers: frozenset[str] = frozenset({"REDACTED"})) -> Normalizer:
        mapping = LeedsMapping(markers)
        return Normalizer(
            PostgresNormalizeStore(self.worker),
            Gate(LocalOpenWindow(), RunMode.NORMAL),
            {mapping.source: mapping},
        )

    async def sql(self, statement: str, **params: Any) -> list[Any]:
        """Run as the administrator (outside row-level security), committing."""
        async with connect(self.cluster, "admin", database=DATABASE) as admin, admin.begin():
            result = await admin.execute(text(statement), params)
            return list(result) if result.returns_rows else []

    async def as_worker(self, statement: str, tenant: UUID = TENANT_A, **params: Any) -> None:
        """Run as the real worker login under the tenant's context, committing."""
        async with (
            connect(self.cluster, "spa_worker", database=DATABASE) as connection,
            connection.begin(),
        ):
            await context.apply(connection, context.TenantContext(tenant, context.AuthMode.SERVICE))
            await connection.execute(text(statement), params)

    async def a_lock_waiter(self) -> None:
        """Return once some backend is waiting for a lock (polled, at most 2 s)."""
        for _ in range(100):
            if await self.sql("SELECT 1 FROM pg_locks WHERE NOT granted LIMIT 1"):
                return
            await asyncio.sleep(0.02)
        raise AssertionError("nothing waited for the lock")

    async def manifests(self, tenant: UUID = TENANT_A) -> list[Any]:
        return await self.sql(
            "SELECT * FROM spa.source_manifest WHERE tenant_id = :t ORDER BY period, version",
            t=tenant,
        )

    async def rows(self, manifest_id: UUID) -> list[Any]:
        return await self.sql(
            "SELECT record_number, line_number, fields FROM spa.raw_row "
            "WHERE manifest_id = :m ORDER BY record_number",
            m=manifest_id,
        )

    async def run_row(self, run_id: UUID | None) -> Any:
        [row] = await self.sql("SELECT * FROM spa.import_run WHERE id = :id", id=run_id)
        return row

    async def audits(self, object_id: UUID) -> list[Any]:
        return await self.sql(
            "SELECT actor_kind, actor_pseudonym, action, object_type, outcome, reason, "
            "before_state, after_state FROM spa.audit_event WHERE object_id = :id "
            "ORDER BY occurred_at",
            id=object_id,
        )

    async def expire(self, manifest_id: UUID, by: str = "1 second") -> None:
        """Move a manifest's staging time back so its deadline has passed by ``by``."""
        await self.sql(
            "UPDATE spa.source_manifest SET staged_at = now() - interval '168 hours' - "
            f"interval '{by}', raw_delete_by = now() - interval '{by}' WHERE id = :id",
            id=manifest_id,
        )

    async def clear(self) -> None:
        """Remove every ingestion row (tests share the module database)."""
        await self.sql("DROP TRIGGER IF EXISTS it_fail_audit ON spa.audit_event")
        await self.sql("UPDATE spa.tenant SET status = 'ACTIVE' WHERE id <> :s", s=TENANT_S)
        async with connect(self.cluster, "admin", database=DATABASE) as admin, admin.begin():
            # Outcomes are immutable by trigger; the test reset alone bypasses that.
            await admin.execute(text("SET LOCAL session_replication_role = replica"))
            await admin.execute(text("DELETE FROM spa.payment"))
            await admin.execute(text("DELETE FROM spa.payment_rejection"))
            await admin.execute(text("DELETE FROM spa.normalized_version"))
        await self.sql("DELETE FROM spa.raw_row")
        await self.sql("ALTER TABLE spa.import_run DISABLE TRIGGER import_run_finished")
        await self.sql(
            "UPDATE spa.import_run SET manifest_id = NULL, outcome = 'FAILED', "
            "reason = 'abandoned', observation_seq = NULL, "
            "finished_at = coalesce(finished_at, now())"
        )
        await self.sql("ALTER TABLE spa.import_run ENABLE TRIGGER import_run_finished")
        await self.sql("DELETE FROM spa.source_manifest")
        await self.sql("DELETE FROM spa.import_run")


@pytest.fixture(name="env")
async def ingest_env(cluster: Cluster, ingest_db: str) -> AsyncIterator[Env]:
    worker = create_async_engine(cluster.url("spa_worker", DATABASE), poolclass=NullPool)
    created = Env(cluster, worker)
    await created.clear()
    try:
        yield created
    finally:
        await worker.dispose()
