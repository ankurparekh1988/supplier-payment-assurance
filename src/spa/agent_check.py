"""The one-time agent-check qualification on the deployed database (SPA-23 §14.1).

Read only, as the worker identity: no claim, seed, requeue or state change, no ledger and
no AI. ``spa.jobs`` injects ``qualify``: only it may import the qualification scope.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.agent.ports import AgentRefusal, QualificationScope, Rows, RunningRun
from spa.agent.tools import parse, scoped_args
from spa.app.lifecycle import WindowClosedError
from spa.db import context
from spa.db.agent_session import AGENT_ROLE, PostgresAgentReads
from spa.db.window_state import admit

SUBJECT_KIND: Final = "spa23.agent-check/1"
PLAIN: Final = re.compile(r"[A-Za-z0-9 -]+")
"""The synthetic source's supplier-name characters: nothing JSON or the wrapper escapes."""
VIEWS: Final = ("spa.agent_case", "spa.agent_member", "spa.agent_flag")
_DENIED: Final = "42501"

Qualify = Callable[
    [AsyncEngine, UUID, UUID, tuple[UUID, UUID]], Awaitable[QualificationScope | AgentRefusal]
]


def subject_digest(
    tenant: UUID, investigation: UUID, case: UUID, requester_directory: UUID, requester_oid: UUID
) -> str:
    """The owner's private digest of the AC8 subject.

    Args:
        tenant (UUID): The test tenant.
        investigation (UUID): The terminal investigation.
        case (UUID): Its case.
        requester_directory (UUID): Its requester's directory.
        requester_oid (UUID): Its requester's object id.

    Returns:
        str: SHA-256 hex over the versioned, key-sorted compact JSON.
    """
    canonical = json.dumps(
        {
            "kind": SUBJECT_KIND, "tenant": str(tenant), "investigation": str(investigation),
            "case": str(case), "requester_directory": str(requester_directory),
            "requester_oid": str(requester_oid),
        },
        sort_keys=True, separators=(",", ":"),
    )  # fmt: skip
    return hashlib.sha256(canonical.encode()).hexdigest()


def plain_name(name: str) -> bool:
    """Whether a supplier name uses only the synthetic source's characters.

    Args:
        name (str): The NFC name.

    Returns:
        bool: True for letters, digits, spaces and hyphens only; the size bound covers no other.
    """
    return PLAIN.fullmatch(name) is not None


def case_ref(case: UUID) -> str:
    """A case's masked reference, so sizing evidence binds to the qualified case privately.

    Args:
        case (UUID): The case.

    Returns:
        str: 16 hex characters.
    """
    return hashlib.sha256(f"spa.case/1:{case}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class CheckReport:
    """The check's result: codes and counts only, never identifiers or values.

    Attributes:
        ok (bool): Every check passed.
        codes (tuple[str, ...]): The passed checks in order, or the one that failed.
        counts (Mapping[str, int | str]): Counts, and the masked ``case_ref`` when qualified.
    """

    ok: bool
    codes: tuple[str, ...]
    counts: Mapping[str, int | str] = field(default_factory=dict)

    def line(self) -> str:
        """The one log line.

        Returns:
            str: ``agent_check result=… codes=…`` and its counts.
        """
        parts = [f"result={'ok' if self.ok else 'fail'}", f"codes={','.join(self.codes)}"]
        parts += [f"{k}={v}" for k, v in self.counts.items()]
        return "agent_check " + " ".join(parts)


class _NoRuns:
    """A qualification has no run: any run-authority question is refused."""

    async def running(self, *_: object) -> RunningRun | AgentRefusal:
        return AgentRefusal.RUN_NOT_STARTED


class _CheckFailedError(Exception):
    def __init__(self, code: str, counts: Mapping[str, int | str] | None = None) -> None:
        super().__init__(code)
        self.code, self.counts = code, dict(counts or {})


class _StatementError(Exception):
    """The probed statement itself failed, after every setup step succeeded."""

    def __init__(self, cause: DBAPIError) -> None:
        super().__init__("statement")
        self.cause = cause


def _denied(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    return (getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)) == _DENIED


async def _begin(conn: AsyncConnection) -> None:
    # Admission first, before any context, role or data statement (design §14.1).
    await conn.begin()
    try:
        await admit(conn)
    except WindowClosedError:
        raise _CheckFailedError("window") from None


async def _service(conn: AsyncConnection, tenant: UUID) -> None:
    await context.apply(conn, context.TenantContext(tenant, context.AuthMode.SERVICE))


async def _candidates(engine: AsyncEngine, tenant: UUID) -> list[Any]:
    async with engine.connect() as conn:
        await _begin(conn)
        await _service(conn, tenant)
        result = await conn.execute(
            text(
                "SELECT id, case_id, requester_directory, requester_oid FROM spa.investigation "
                "WHERE tenant_id = :t AND state = 'INCOMPLETE' "
                "AND reason_code = 'agent_not_available' AND NOT in_flight"
            ),
            {"t": tenant},
        )
        return list(result)


async def _pinned_members(engine: AsyncEngine, tenant: UUID, scope: QualificationScope) -> set[str]:
    async with engine.connect() as conn:
        await _begin(conn)
        await _service(conn, tenant)
        result = await conn.execute(
            text("SELECT payment_id FROM spa.case_payment WHERE case_id = :c AND revision_no = :r"),
            {"c": scope.case_id, "r": scope.revision_no},
        )
        return {str(r.payment_id) for r in result}


async def _foreign_case(engine: AsyncEngine, other_tenant: UUID) -> tuple[UUID, int]:
    """The second tenant's earliest case with members at its revision, read as the worker."""
    async with engine.connect() as conn:
        await _begin(conn)
        await _service(conn, other_tenant)
        found = (
            await conn.execute(
                text(
                    "SELECT c.id, c.revision_no FROM spa.review_case c WHERE c.tenant_id = :t "
                    "AND EXISTS (SELECT 1 FROM spa.case_payment p WHERE p.case_id = c.id "
                    "AND p.revision_no = c.revision_no) ORDER BY c.created_at, c.id LIMIT 1"
                ),
                {"t": other_tenant},
            )
        ).first()
    if found is None:
        raise _CheckFailedError("foreign_fixture")
    return UUID(str(found.id)), int(found.revision_no)


async def _as_agent(
    engine: AsyncEngine,
    statement: str,
    tenant_context: context.TenantContext | None,
    pin: tuple[UUID, int] | None,
) -> list[Any]:
    """Run one statement as the agent role, in a transaction that is always rolled back.

    A failed setup step is ``setup``, never evidence; only the statement's own failure is
    raised as :class:`_StatementError`, for the probe to judge.
    """
    async with engine.connect() as conn:
        try:
            await _begin(conn)
            try:
                if tenant_context is not None:
                    await context.apply(conn, tenant_context)
                if pin is not None:
                    for key, value in (
                        ("app.agent_case", str(pin[0])),
                        ("app.agent_revision", str(pin[1])),
                    ):
                        await conn.execute(
                            text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value}
                        )
                await conn.execute(text(f"SET LOCAL ROLE {AGENT_ROLE}"))
            except DBAPIError:
                raise _CheckFailedError("setup") from None
            try:
                return list(await conn.execute(text(statement)))
            except DBAPIError as exc:
                raise _StatementError(exc) from None
        finally:
            await conn.rollback()


async def _refused(engine: AsyncEngine, statement: str, scope: QualificationScope) -> bool:
    member = context.TenantContext(scope.tenant_id, context.AuthMode.MEMBER)
    try:
        await _as_agent(engine, statement, member, (scope.case_id, scope.revision_no))
    except _StatementError as failed:
        return _denied(failed.cause)
    return False


async def _view_rows(
    engine: AsyncEngine, tenant_context: context.TenantContext | None, pin: tuple[UUID, int] | None
) -> int:
    total = 0
    for view in VIEWS:
        try:
            [(n,)] = await _as_agent(engine, f"SELECT count(*) FROM {view}", tenant_context, pin)  # noqa: S608
        except _StatementError:
            raise _CheckFailedError("view_read") from None
        total += int(n)
    return total


async def _run(
    engine: AsyncEngine, subject: str, qualify: Qualify, tenant: UUID, other_tenant: UUID
) -> tuple[list[str], dict[str, int | str]]:
    passed: list[str] = []
    found = await _candidates(engine, tenant)
    if len(found) != 1:
        raise _CheckFailedError("subject_count", {"candidates": len(found)})  # never a guess
    [row] = found
    digest = subject_digest(tenant, row.id, row.case_id, row.requester_directory, row.requester_oid)
    if digest != subject:
        raise _CheckFailedError("subject_mismatch")
    passed.append("subject")
    scope = await qualify(engine, tenant, row.id, (row.requester_directory, row.requester_oid))
    if not isinstance(scope, QualificationScope):
        raise _CheckFailedError(f"qualify_{scope.value}")
    passed.append("qualify")
    reads = PostgresAgentReads(engine, _NoRuns())
    read: dict[str, Rows] = {}
    for template in ("get_case", "case_members", "list_case_flags"):
        got = await reads.read(scope, template, {}, 50)
        if not isinstance(got, Rows):
            raise _CheckFailedError(f"reads_{got.value}")
        read[template] = got
    if len(read["get_case"].rows) != 1:
        raise _CheckFailedError("reads_case")
    passed.append("reads")
    members = read["case_members"].rows
    ids = {str(m["payment_id"]) for m in members}
    if not ids or ids != await _pinned_members(engine, tenant, scope):
        raise _CheckFailedError("members")
    passed.append("members")
    refs = {f"p{n}": UUID(str(m["payment_id"])) for n, m in enumerate(members, start=1)}
    outside = parse(
        "query_payments", f'{{"template":"member_detail","payment_ref":"p{len(refs) + 1}"}}'
    )
    if outside is None or scoped_args(outside, refs) is not AgentRefusal.OUT_OF_SCOPE:
        raise _CheckFailedError("scope")
    passed.append("scope")
    # Fixed statements over fixed table names: denied by grants, never by a read-only session.
    for table in ("case_payment", "payment"):
        select_denied = await _refused(engine, f"SELECT 1 FROM spa.{table} LIMIT 1", scope)  # noqa: S608
        insert = f"INSERT INTO spa.{table} (tenant_id) VALUES ('{uuid4()}')"  # noqa: S608
        insert_denied = await _refused(engine, insert, scope)
        if not (select_denied and insert_denied):
            raise _CheckFailedError("base_tables")
    passed.append("base_tables")
    if not await _refused(engine, "SELECT * FROM spa.case_evidence_state()", scope):
        raise _CheckFailedError("functions")
    passed.append("functions")
    pin = (scope.case_id, scope.revision_no)
    if await _view_rows(engine, None, None):
        raise _CheckFailedError("views_unset")
    passed.append("views_unset")
    engagement = context.Engagement(
        uuid4(), date(2000, 1, 1), date(2099, 12, 31), frozenset({"payment"})
    )
    auditor = context.TenantContext(tenant, context.AuthMode.AUDITOR, engagement=engagement)
    if await _view_rows(engine, auditor, pin):
        raise _CheckFailedError("views_auditor")
    passed.append("views_auditor")
    # The second tenant's real case: its own member context sees it, ours sees none of it.
    foreign = await _foreign_case(engine, other_tenant)
    own = context.TenantContext(other_tenant, context.AuthMode.MEMBER)
    if not await _view_rows(engine, own, foreign):
        raise _CheckFailedError("foreign_fixture")
    ours = context.TenantContext(tenant, context.AuthMode.MEMBER)
    if await _view_rows(engine, ours, foreign):
        raise _CheckFailedError("views_other_tenant")
    passed.append("views_other_tenant")
    raw = (m.get("supplier_name") for m in members)
    names = {unicodedata.normalize("NFC", n) for n in raw if isinstance(n, str) and n.strip()}
    counts: dict[str, int | str] = {
        "case_ref": case_ref(scope.case_id), "revision": scope.revision_no,
        "members": len(members), "flags": len(read["list_case_flags"].rows),
        "distinct_names": len(names), "plain_names": int(all(plain_name(n) for n in names)),
        "longest_name_bytes": max((len(n.encode()) for n in names), default=0),
    }  # fmt: skip
    return passed, counts


async def agent_check(
    engine: AsyncEngine, subject: str, qualify: Qualify, *, tenant: UUID, other_tenant: UUID
) -> CheckReport:
    """Qualify the AC8 subject and prove the agent's read path and isolation around it.

    Args:
        engine (AsyncEngine): The cache-off agent engine on the worker login.
        subject (str): The owner's subject digest (``SPA_AGENT_CHECK_SUBJECT``).
        qualify (Qualify): ``spa.db.agent_qualify.qualify``, injected by ``spa.jobs``.
        tenant (UUID): The synthetic test tenant, set before anything is read.
        other_tenant (UUID): The second test tenant, whose real case is the negative fixture.

    Returns:
        CheckReport: Every check passed, or the first that failed.
    """
    try:
        passed, counts = await _run(engine, subject, qualify, tenant, other_tenant)
    except _CheckFailedError as failed:
        return CheckReport(False, (failed.code,), failed.counts)
    return CheckReport(True, tuple(passed), counts)
