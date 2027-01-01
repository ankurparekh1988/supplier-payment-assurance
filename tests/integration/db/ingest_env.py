"""Shared setup for the ingestion tests: a migrated database and the real worker login."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.councils.leeds import HEADER, SPEC
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.app.ingest import (
    Download,
    IngestFailedError,
    Ingestor,
    NotModified,
    Observation,
    SourceSpec,
    StageRequest,
    parse,
)
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.normalize import Normalizer
from spa.db import context
from spa.db.ingest import PostgresIngestStore, PostgresStagingStore
from spa.db.normalize import PostgresNormalizeStore
from spa.db.statistics import STAGES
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


# Autovacuum stays off for every relation the jobs check, in this disposable database only:
# a background ANALYZE that overlaps a test's uncommitted insert records the table with
# pages and no rows, which the jobs then refuse. Each test takes the statistics it needs.
AUTOVACUUM_OFF = tuple(sorted({t for names in STAGES.values() for t in names}))


async def _autovacuum_off(cluster: Cluster) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for table in AUTOVACUUM_OFF:
            await admin.execute(text(f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)"))


def prepare_ingest_db(cluster: Cluster) -> None:
    """Recreate, provision, migrate and seed the ingestion test database."""
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    result = migrate(cluster, "upgrade", "head", database=DATABASE)
    assert result.returncode == 0, result.stderr
    run(_seed(cluster))
    run(_autovacuum_off(cluster))


@pytest.fixture(scope="module")
def ingest_db(cluster: Cluster) -> Iterator[str]:
    prepare_ingest_db(cluster)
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


def stage_request(run_id: UUID, body: bytes) -> StageRequest:
    """Build tenant A's September staging request for a started run, as the use case would."""
    fetched = download(body)
    return StageRequest(
        TENANT_A,
        run_id,
        SPEC,
        SEPTEMBER,
        fetched.resource_name,
        fetched.url,
        fetched.effective_url,
        fetched.etag,
        None,
        fetched.sha256,
        len(body),
        fetched.fetched_at,
        parse(body, HEADER),
    )


@dataclass
class ScriptedSource:
    """Returns prepared results in order; records what it was offered."""

    results: list[Download | NotModified | IngestFailedError]
    offered: list[Observation | None] = field(default_factory=list)
    spec: SourceSpec = SPEC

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

    def ingestor(
        self, *results: Download | NotModified | IngestFailedError, spec: SourceSpec = SPEC
    ) -> Ingestor:
        return Ingestor(
            ScriptedSource(list(results), spec=spec),
            self.store(),
            Gate(LocalOpenWindow(), RunMode.NORMAL),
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

    @asynccontextmanager
    async def worker_transaction(self, tenant: UUID = TENANT_A) -> AsyncIterator[AsyncConnection]:
        """Open one transaction as the real worker login under the tenant's context.

        It commits when the block ends and rolls back if the block raises.
        """
        async with (
            connect(self.cluster, "spa_worker", database=DATABASE) as connection,
            connection.begin(),
        ):
            await context.apply(connection, context.TenantContext(tenant, context.AuthMode.SERVICE))
            yield connection

    async def as_worker(self, statement: str, tenant: UUID = TENANT_A, **params: Any) -> None:
        """Run as the real worker login under the tenant's context, committing."""
        async with self.worker_transaction(tenant) as connection:
            await connection.execute(text(statement), params)

    async def waits_on_a_lock(self, pid: int) -> None:
        """Return once this backend is waiting for a lock (polled, at most 5 s)."""
        for _ in range(100):
            if await self.sql(
                "SELECT 1 FROM pg_stat_activity WHERE pid = :p AND wait_event_type = 'Lock'",
                p=pid,
            ):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"backend {pid} never waited for a lock")

    async def fail_audit(self, action: str) -> None:
        """Make every audit row with this action fail to insert, until :meth:`clear`."""
        await self.sql(
            "CREATE OR REPLACE FUNCTION public.it_fail_audit() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN IF NEW.action = TG_ARGV[0] THEN RAISE EXCEPTION 'it'; END IF; "
            "RETURN NEW; END $$"
        )
        await self.sql(
            "CREATE TRIGGER it_fail_audit BEFORE INSERT ON spa.audit_event FOR EACH ROW "
            f"EXECUTE FUNCTION public.it_fail_audit('{action}')"
        )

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

    async def manifest(self, manifest_id: UUID | None) -> Any:
        [row] = await self.sql("SELECT * FROM spa.source_manifest WHERE id = :id", id=manifest_id)
        return row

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
        # One TRUNCATE of exactly these tables (no CASCADE): each starts the test never
        # analyzed and with no pages (asserted). That alone doesn't keep the refused state
        # away (an ANALYZE overlapping an uncommitted insert records pages and no rows), so
        # autovacuum stays off for the checked relations (asserted too).
        async with connect(self.cluster, "admin", database=DATABASE) as admin, admin.begin():
            # Outcomes are immutable by trigger; the test reset alone bypasses that.
            await admin.execute(text("SET LOCAL session_replication_role = replica"))
            await admin.execute(text("TRUNCATE " + ", ".join(f"spa.{t}" for t in CLEARED)))
            left = await admin.execute(
                text("SELECT relname FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
                     "AND relname = ANY(:names) AND (relpages > 0 OR reltuples >= 0)"),
                {"names": sorted({t for tables in STAGES.values() for t in tables})},
            )  # fmt: skip
            assert not list(left), "a checked relation kept pages or statistics"
            on = await admin.execute(
                text("SELECT relname FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
                     "AND relname = ANY(:names) "
                     "AND NOT 'autovacuum_enabled=off' = ANY(coalesce(reloptions, '{}'))"),
                {"names": list(AUTOVACUUM_OFF)},
            )  # fmt: skip
            assert not list(on), "autovacuum was re-enabled for a checked relation"


CLEARED = (
    "anomaly_decision", "anomaly_case", "anomaly_flag", "anomaly_run",
    "case_file_draft", "evidence_registration", "agent_run",
    "investigation_request", "investigation", "review_decision", "case_build_seal",
    "case_build_batch",
    "case_build_supersede", "case_link", "case_build_case", "case_payment", "case_flag",
    "case_revision_seal",
    "case_revision", "review_case", "case_build_batch_plan", "case_build_target",
    "case_build", "duplicate_run_seal", "duplicate_flag", "duplicate_reversal",
    "duplicate_run_slot", "duplicate_run", "screening_decision", "screening_hit", "screening_case",
    "screening_result", "screening_run", "sanction_load", "sanction_entry", "sanction_list",
    "rule_query_embedding", "rule_clause_embedding", "rule_clause", "rule_version", "rulebook",
    "supplier_company", "company_check",
    "supplier_resolution", "supplier_alias",
    "supplier_key", "supplier", "payment", "payment_rejection", "normalized_version",
    "raw_row", "source_manifest", "import_run",
)  # fmt: skip
"""Every ingestion table a test may fill, cleared together before each test."""


@asynccontextmanager
async def open_env(cluster: Cluster) -> AsyncIterator[Env]:
    """Open a cleared environment on the ingestion database; dispose its engine after."""
    worker = create_async_engine(cluster.url("spa_worker", DATABASE), poolclass=NullPool)
    created = Env(cluster, worker)
    await created.clear()
    try:
        yield created
    finally:
        await worker.dispose()


@pytest.fixture(name="env")
async def ingest_env(cluster: Cluster, ingest_db: str) -> AsyncIterator[Env]:
    async with open_env(cluster) as created:
        yield created
