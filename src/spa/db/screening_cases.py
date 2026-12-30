"""Screening case reads and decisions on the API role's authorized connection.

Every statement names the context's tenant as well as relying on row-level security,
and SCREENING rows are visible only when the transaction holds the screening
permission, so a role without it reads nothing here, not even counts.
"""

# SQL is built only from module constants (the tenant expression), never from input.
# ruff: noqa: S608

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.errors import RetryLaterError
from spa.app.screening_cases import (
    CheckRecord,
    DecisionRecord,
    HitRecord,
    LockedScreeningCase,
    ScreeningCaseDetail,
    ScreeningCaseRow,
)
from spa.db.rls import CURRENT_TENANT

_RETRY_STATES = frozenset({"40001", "40P01", "55P03", "57014"})

_NAME = (
    "(SELECT a.exact_name FROM spa.supplier s JOIN spa.supplier_alias a "
    "ON a.tenant_id = s.tenant_id AND a.rule_version = s.origin_rule_version "
    "AND a.name_key = s.origin_key WHERE s.tenant_id = c.tenant_id AND s.id = c.supplier_id "
    'ORDER BY a.exact_name COLLATE "C" LIMIT 1) AS supplier'
)
_CASE = (
    f"SELECT c.id, c.supplier_id, {_NAME}, c.subject_kind, h.subject_form, c.unique_id, "
    "e.kind AS entry_kind, e.regime, h.result, h.score, c.status, c.version, c.opened_at, "
    "c.head_hit_id "
    "FROM spa.screening_case c JOIN spa.screening_hit h "
    "ON h.tenant_id = c.tenant_id AND h.id = c.head_hit_id "
    "JOIN spa.sanction_entry e ON e.list_id = h.list_id AND e.unique_id = h.unique_id "
    f"WHERE c.tenant_id = {CURRENT_TENANT}"
)
_LIST = text(
    _CASE + " AND c.status = ANY(:statuses) "
    "ORDER BY (h.result = 'STRONG') DESC, h.score DESC, c.opened_at, c.id "
    "LIMIT :limit OFFSET :offset"
)
_COUNT = text(
    "SELECT count(*) FROM spa.screening_case c "
    f"WHERE c.tenant_id = {CURRENT_TENANT} AND c.status = ANY(:statuses)"
)
_ONE = text(_CASE + " AND c.id = :c")
_HITS = text(
    "SELECT h.id, h.result, h.score, h.subject_kind, h.subject_form, h.matched_form, h.agreed, "
    "h.relationship, h.control_band, h.source_date, e.kind AS entry_kind, e.regime, "
    "e.designated_on, l.generated_on, u.load_sequence, u.started_at, "
    "count(*) OVER () AS total "
    "FROM spa.screening_hit h "
    "JOIN spa.sanction_entry e ON e.list_id = h.list_id AND e.unique_id = h.unique_id "
    "JOIN spa.sanction_list l ON l.id = h.list_id "
    "JOIN spa.screening_run u ON u.tenant_id = h.tenant_id AND u.id = h.run_id "
    f"WHERE h.tenant_id = {CURRENT_TENANT} AND h.case_id = :c "
    "ORDER BY (h.id = :head) DESC, h.created_at DESC, h.id LIMIT :limit"
)
_DECISIONS = text(
    "SELECT id, decision, comment, case_version, hit_id, actor_role, decided_at, "
    "count(*) OVER () AS total FROM spa.screening_decision "
    f"WHERE tenant_id = {CURRENT_TENANT} AND case_id = :c "
    "ORDER BY decided_at DESC, id LIMIT :limit"
)
_DECISION = text(
    "SELECT id, decision, comment, case_version, hit_id, actor_role, decided_at "
    f"FROM spa.screening_decision WHERE tenant_id = {CURRENT_TENANT} AND id = :d"
)
_LATEST = text(
    "SELECT r.result, r.direct_state, r.direct_reason, r.identity_state, r.identity_reason, "
    "r.related_state, r.related_reason FROM spa.screening_result r JOIN spa.screening_run u "
    "ON u.tenant_id = r.tenant_id AND u.id = r.run_id "
    f"WHERE r.tenant_id = {CURRENT_TENANT} AND r.supplier_id = :s "
    "ORDER BY u.finished_at DESC, u.id LIMIT 1"
)
_PAID = text(
    "SELECT count(*) AS payments, coalesce(sum(p.amount), 0) AS total "
    "FROM spa.payment_supplier s JOIN spa.payment p "
    "ON p.tenant_id = s.tenant_id AND p.id = s.payment_id "
    f"WHERE s.tenant_id = {CURRENT_TENANT} AND s.supplier_id = :s AND p.payment_date >= :since"
)
_LOCK = text(
    "SELECT status, version, head_hit_id FROM spa.screening_case "
    f"WHERE id = :c AND tenant_id = {CURRENT_TENANT} FOR UPDATE"
)
_NOW = text("SELECT clock_timestamp()")
_FIND = text(
    "SELECT id, case_id, request_digest FROM spa.screening_decision "
    f"WHERE tenant_id = {CURRENT_TENANT} AND actor_pseudonym = :ps AND idempotency_key = :key"
)
_INSERT = text(
    "INSERT INTO spa.screening_decision (tenant_id, id, case_id, case_version, hit_id, "
    "decision, comment, actor_pseudonym, actor_role, idempotency_key, request_digest, "
    "restricted_class) VALUES (:t, :id, :c, :v, :h, :d, :comment, :ps, "
    "'compliance_reviewer', :key, :digest, 'SCREENING') "
    "ON CONFLICT (tenant_id, actor_pseudonym, idempotency_key) DO NOTHING RETURNING id"
)
_STATUS = text(
    "UPDATE spa.screening_case SET status = :s WHERE id = :c AND version = :v "
    f"AND status = 'OPEN' AND tenant_id = {CURRENT_TENANT}"
)


def _row(r: Any) -> ScreeningCaseRow:
    return ScreeningCaseRow(
        r.id, r.supplier_id, r.supplier, r.subject_kind, r.subject_form, r.unique_id,
        r.entry_kind, r.regime, r.result, f"{r.score:.2f}", r.status, r.version, r.opened_at,
    )  # fmt: skip


def _hit(r: Any) -> HitRecord:
    return HitRecord(
        r.id, r.result, f"{r.score:.2f}", r.subject_kind, r.subject_form, r.matched_form,
        tuple((str(k), str(v)) for k, v in r.agreed), r.relationship, tuple(r.control_band),
        r.source_date, r.entry_kind, r.regime, r.designated_on, r.generated_on,
        r.load_sequence, r.started_at,
    )  # fmt: skip


def _decision(r: Any) -> DecisionRecord:
    return DecisionRecord(
        r.id, r.decision, r.comment, r.case_version, r.hit_id, r.actor_role, r.decided_at
    )


class PostgresScreeningCases:
    """Screening case reads and decisions in the request's transaction."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Keep the connection.

        Args:
            connection (AsyncConnection): The request's transaction, its context set.
        """
        self._connection = connection

    async def _run(self, statement: Any, params: dict[str, Any]) -> Any:
        try:
            return await self._connection.execute(statement, params)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) in _RETRY_STATES:
                raise RetryLaterError("lock wait or timeout") from None
            raise

    async def list_cases(
        self, statuses: Sequence[str], limit: int, offset: int
    ) -> tuple[list[ScreeningCaseRow], int]:
        """Return a page of cases, Strong first, and the matching total.

        Args:
            statuses (Sequence[str]): The statuses wanted.
            limit (int): Rows wanted.
            offset (int): Rows skipped.

        Returns:
            tuple[list[ScreeningCaseRow], int]: The page and the total.
        """
        params = {"statuses": list(statuses), "limit": limit, "offset": offset}
        rows = (await self._run(_LIST, params)).all()
        total = (await self._run(_COUNT, {"statuses": list(statuses)})).scalar_one()
        return [_row(r) for r in rows], int(total)

    async def detail(self, case_id: UUID, history: int) -> ScreeningCaseDetail | None:
        """Return one case with its head, history, payments and the supplier's checks.

        Args:
            case_id (UUID): The case.
            history (int): The most hits and decisions returned.

        Returns:
            ScreeningCaseDetail | None: None when not visible.
        """
        found = (await self._run(_ONE, {"c": case_id})).first()
        if found is None:
            return None
        case = _row(found)
        params = {"c": case_id, "head": found.head_hit_id, "limit": history}
        hit_rows = (await self._run(_HITS, params)).all()
        decided = (await self._run(_DECISIONS, {"c": case_id, "limit": history})).all()
        head = _hit(hit_rows[0])
        paid_payments: int | None = None
        paid_total: Decimal | None = None
        if head.designated_on is not None:
            since = {"s": case.supplier_id, "since": head.designated_on}
            paid = (await self._run(_PAID, since)).one()
            paid_payments, paid_total = int(paid.payments), Decimal(paid.total)
        latest = (await self._run(_LATEST, {"s": case.supplier_id})).first()
        checks: tuple[CheckRecord, ...] = ()
        if latest is not None:
            checks = tuple(
                CheckRecord(name, state, reason)
                for name, state, reason in (
                    ("DIRECT", latest.direct_state, latest.direct_reason),
                    ("IDENTITY", latest.identity_state, latest.identity_reason),
                    ("RELATED", latest.related_state, latest.related_reason),
                )
            )
        return ScreeningCaseDetail(
            case, head, tuple(_hit(r) for r in hit_rows), int(hit_rows[0].total),
            tuple(_decision(r) for r in decided), int(decided[0].total) if decided else 0,
            paid_payments, paid_total, checks, latest.result if latest else None,
        )  # fmt: skip

    async def lock(self, case_id: UUID) -> LockedScreeningCase | None:
        """Lock the case row for a decision.

        Args:
            case_id (UUID): The case.

        Returns:
            LockedScreeningCase | None: None when not visible.
        """
        r = (await self._run(_LOCK, {"c": case_id})).first()
        return None if r is None else LockedScreeningCase(r.status, r.version, r.head_hit_id)

    async def now(self) -> datetime:
        """Return the database clock.

        Returns:
            datetime: ``clock_timestamp()``.
        """
        value: datetime = (await self._run(_NOW, {})).scalar_one()
        return value

    async def find_decision(self, pseudonym: str, key: UUID) -> tuple[UUID, UUID, str] | None:
        """Return the person's decision under this key, if any.

        Args:
            pseudonym (str): The person's pseudonym.
            key (UUID): The idempotency key.

        Returns:
            tuple[UUID, UUID, str] | None: Its id, case and request digest.
        """
        r = (await self._run(_FIND, {"ps": pseudonym, "key": key})).first()
        return None if r is None else (r.id, r.case_id, r.request_digest)

    async def decision(self, decision_id: UUID) -> DecisionRecord | None:
        """Return one decision.

        Args:
            decision_id (UUID): The decision.

        Returns:
            DecisionRecord | None: None when not visible.
        """
        r = (await self._run(_DECISION, {"d": decision_id})).first()
        return None if r is None else _decision(r)

    async def insert_decision(self, row: dict[str, object]) -> bool:
        """Insert the decision.

        Args:
            row (dict[str, object]): Its values.

        Returns:
            bool: False when the person's key was taken by a concurrent request.
        """
        return (await self._run(_INSERT, dict(row))).first() is not None

    async def set_status(self, case_id: UUID, status: str, version: int) -> int:
        """Set the decided status on the open case at that version.

        Args:
            case_id (UUID): The case.
            status (str): CONFIRMED or FALSE_POSITIVE.
            version (int): The version decided.

        Returns:
            int: Rows changed.
        """
        result = await self._run(_STATUS, {"c": case_id, "s": status, "v": version})
        return int(result.rowcount)
