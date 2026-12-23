"""Case-file rows over a real running investigation, under the real logins (migration 0015)."""

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.db import context
from spa.domain.ledger import run_id
from tests.integration.db.ingest_env import DATABASE, TENANT_A
from tests.integration.db.people import ANALYST
from tests.integration.db.support import connect
from tests.integration.db.test_investigations import Inv
from tests.tokens import DIRECTORY

RUN_COLUMNS = (
    "tenant_id, investigation_id, run_no, attempt, run_id, case_id, revision_no, "
    "requester_directory, requester_oid, case_status, case_version, build_id, "
    "build_generation, ledger_generation, approval_digest, prompt_version, deployment, "
    "restricted_class"
)
DRAFT_COLUMNS = (
    "tenant_id, run_id, investigation_id, case_id, revision_no, status, published_at, "
    "requester_directory, requester_oid, assessment, claims, reasoning, missing, next_steps, "
    "limitations, model, prompt_version, generated_at, build_id, case_version, draft, "
    "manifest, candidate_digest, restricted_class"
)
_JSON = {"claims", "reasoning", "missing", "next_steps", "limitations", "draft", "manifest"}


@dataclass(frozen=True)
class Running:
    """A requested investigation, its run id and its case head."""

    row: Any
    rid: UUID
    head: Any


async def requested(inv: Inv, case_id: UUID | None = None, oid: UUID = ANALYST) -> Running:
    """Request an investigation (QUEUED, holding the slot) and read its case head."""
    case_id = case_id or inv.cases_a[0].id
    assert (await inv.request(oid, case_id)).status_code == 202
    row = await inv.row(case_id)
    [head] = await inv.sql(
        # The current build holding the head revision, as the binding reads it.
        "SELECT c.revision_no, c.version, c.status, b.id AS build_id, b.generation "
        "FROM spa.review_case c JOIN spa.case_build_case p "
        "ON p.case_id = c.id AND p.revision_no = c.revision_no "
        "JOIN spa.case_build b ON b.id = p.build_id WHERE c.id = :c "
        "ORDER BY b.generation DESC LIMIT 1",
        c=case_id,
    )
    return Running(row, run_id(row.tenant_id, row.id, row.run_no, row.attempt), head)


def digest(label: str) -> str:
    """A synthetic SHA-256 hex digest."""
    return hashlib.sha256(label.encode()).hexdigest()


def run_values(r: Running, **changes: Any) -> dict[str, Any]:
    """An ``agent_run`` binding row for ``r``."""
    values: dict[str, Any] = {
        "tenant_id": r.row.tenant_id, "investigation_id": r.row.id, "run_no": r.row.run_no,
        "attempt": r.row.attempt, "run_id": r.rid, "case_id": r.row.case_id,
        "revision_no": r.head.revision_no, "requester_directory": r.row.requester_directory,
        "requester_oid": r.row.requester_oid, "case_status": r.head.status,
        "case_version": r.head.version, "build_id": r.head.build_id,
        "build_generation": r.head.generation, "ledger_generation": 1,
        "approval_digest": digest(str(r.rid)), "prompt_version": "dup-investigate/1",
        "deployment": "synthetic-chat", "restricted_class": "STANDARD",
    }  # fmt: skip
    values.update(changes)
    return values


def draft_values(r: Running, **changes: Any) -> dict[str, Any]:
    """A ``PENDING`` ``case_file_draft`` row for ``r``."""
    values: dict[str, Any] = {
        "tenant_id": r.row.tenant_id, "run_id": r.rid, "investigation_id": r.row.id,
        "case_id": r.row.case_id, "revision_no": r.head.revision_no, "status": "PENDING",
        "published_at": None, "requester_directory": r.row.requester_directory,
        "requester_oid": r.row.requester_oid, "assessment": "undetermined", "claims": [],
        "reasoning": [], "missing": [{"code": "invoice_reference", "subject": "c1"}],
        "next_steps": [], "limitations": [], "model": "gpt-5.4-mini-2026-03-17",
        "prompt_version": "dup-investigate/1", "generated_at": datetime.now(UTC),
        "build_id": r.head.build_id, "case_version": r.head.version,
        "draft": {"assessment": "undetermined"}, "manifest": {"entries": []},
        "candidate_digest": digest("candidate"), "restricted_class": "STANDARD",
    }  # fmt: skip
    values.update(changes)
    return values


def _insert(table: str, columns: str) -> Any:
    names = [c.strip() for c in columns.split(",")]
    params = ", ".join(f"CAST(:{n} AS jsonb)" if n in _JSON else f":{n}" for n in names)
    return text(f"INSERT INTO spa.{table} ({columns}) VALUES ({params})")


INSERT_RUN = _insert("agent_run", RUN_COLUMNS)
INSERT_DRAFT = _insert("case_file_draft", DRAFT_COLUMNS)
INSERT_EVIDENCE = text(
    "INSERT INTO spa.evidence_registration (tenant_id, run_id, evidence_id, investigation_id, "
    "case_id, revision_no, kind, request_nos, source_binding, fields, text_digests, provenance, "
    "restricted_class) VALUES (:tenant_id, :run_id, :evidence_id, :investigation_id, :case_id, "
    ":revision_no, 'member', ARRAY[1]::smallint[], '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, "
    "'SYNTHETIC', 'STANDARD')"
)


def bound(values: dict[str, Any]) -> dict[str, Any]:
    """Parameters for an insert: JSON columns serialized."""
    return {k: json.dumps(v) if k in _JSON else v for k, v in values.items()}


@asynccontextmanager
async def as_role(
    inv: Inv,
    role: str,
    *,
    tenant: UUID = TENANT_A,
    oid: UUID | None = None,
    commit: bool = False,
) -> AsyncIterator[AsyncConnection]:
    """A transaction as ``role`` in the tenant: member context for ``oid``, else service."""
    login = "spa_worker" if role == "spa_agent_ro" else role
    async with connect(inv.cluster, login, database=DATABASE) as connection:
        await connection.begin()
        if oid is None:
            ctx = context.TenantContext(tenant, context.AuthMode.SERVICE)
        else:
            subject = context.IdentityContext(oid, DIRECTORY)
            ctx = context.TenantContext(tenant, context.AuthMode.MEMBER, subject=subject)
        await context.apply(connection, ctx)
        if role == "spa_agent_ro":
            await connection.execute(text("SET LOCAL ROLE spa_agent_ro"))
        try:
            yield connection
        finally:
            if commit:
                await connection.commit()
            else:
                await connection.rollback()


async def insert_run(inv: Inv, r: Running, **changes: Any) -> dict[str, Any]:
    """Insert and commit a binding row as the worker."""
    values = run_values(r, **changes)
    async with as_role(inv, "spa_worker", commit=True) as worker:
        await worker.execute(INSERT_RUN, bound(values))
    return values


async def insert_draft(inv: Inv, r: Running, **changes: Any) -> dict[str, Any]:
    """Insert and commit a draft row as the worker."""
    values = draft_values(r, **changes)
    async with as_role(inv, "spa_worker", commit=True) as worker:
        await worker.execute(INSERT_DRAFT, bound(values))
    return values
