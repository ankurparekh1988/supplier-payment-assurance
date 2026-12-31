"""Anomaly case reads and decisions on the API role's authorized connection (SPA-16).

Every by-id statement also names the context's tenant: row-level security is the
boundary, and an id is never trusted as one on its own. Evidence currency is read only
through ``spa.anomaly_evidence_state()``.
"""

# Statements interpolate only fixed fragments and the tenant expression; values bind.
# ruff: noqa: S608

import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.anomaly_cases import (
    AnomalyDecisionView,
    AnomalyDetail,
    AnomalySummary,
    HistoryPayment,
    LockedAnomaly,
    Position,
    RuleView,
)
from spa.app.cases import DuplicateKeyError, PostDissolution, StoredDecision
from spa.app.errors import EvidenceNotCurrentError, RetryLaterError
from spa.db.rls import CURRENT_TENANT

_RANK = "(CASE c.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END)"
# A superseded case's exposure and credit mark were its old flag's; no rule flags it now.
_COLUMNS = (
    "c.id, c.payment_id, c.source, c.period, p.payment_date, p.supplier_name, c.status, "
    "c.severity, c.kinds, p.amount, "
    "CASE WHEN c.status = 'SUPERSEDED' THEN NULL ELSE c.exposure END AS exposure, "
    "c.credit_unresolved AND c.status <> 'SUPERSEDED' AS credit_unresolved, c.version, "
    "c.head_run_id, coalesce(e.state = 'CURRENT', false) AS evidence_current, p.card_payment"
)
_FROM = (
    "FROM spa.anomaly_case c JOIN spa.payment p ON p.tenant_id = c.tenant_id "
    "AND p.id = c.payment_id "
    "LEFT JOIN spa.anomaly_evidence_state() e ON e.run_id = c.head_run_id "
)
_LIST = text(
    f"SELECT {_COLUMNS} {_FROM}"
    f"WHERE c.tenant_id = {CURRENT_TENANT} AND c.status = ANY(:statuses) "
    "AND (CAST(:kind AS text) IS NULL OR CAST(:kind AS text) = ANY(c.kinds)) "
    "AND (CAST(:severity AS text) IS NULL OR c.severity = :severity) "
    f"AND (CAST(:rank AS integer) IS NULL OR {_RANK} > :rank OR ({_RANK} = :rank "
    "AND (p.amount < CAST(:amount AS numeric) OR (p.amount = CAST(:amount AS numeric) "
    "AND c.id > CAST(:after AS uuid))))) "
    f"ORDER BY {_RANK}, p.amount DESC, c.id LIMIT :limit"
)
_GAPS = text(
    "SELECT split_part(e.k, '.', 1) || '.' || split_part(e.k, '.', 3) AS key, "
    "sum(e.v::int)::int AS n FROM (SELECT DISTINCT ON (source, period) counts "
    "FROM spa.anomaly_run ORDER BY source, period, sealed_at DESC, id DESC) r, "
    "jsonb_each_text(r.counts) AS e(k, v) WHERE e.k LIKE '%.GAP.%' GROUP BY 1 ORDER BY 1"
)
_DETAIL = text(
    f"SELECT {_COLUMNS}, f.outcomes, f.reversal, f.credit_id, "
    "(SELECT coalesce(json_agg(d ORDER BY d.decided_at DESC, d.id), '[]') FROM ("
    " SELECT id, decision, final, case_version, actor_role, decided_at "
    " FROM spa.anomaly_decision WHERE tenant_id = c.tenant_id AND case_id = c.id "
    " ORDER BY decided_at DESC, id LIMIT 20) d) AS decisions "
    f"{_FROM}"
    "LEFT JOIN LATERAL (SELECT x.outcomes, x.reversal, x.credit_id FROM spa.anomaly_flag x "
    " WHERE x.tenant_id = c.tenant_id AND x.run_id = c.head_run_id "
    " AND x.payment_id = c.payment_id ORDER BY x.kind LIMIT 1) f ON true "
    f"WHERE c.id = :c AND c.tenant_id = {CURRENT_TENANT}"
)
# The payments the run's history rules named, this tenant's only, published by the as-of
# month, in canonical order.
_HISTORY = text(
    "SELECT id, payment_date, amount, card_payment FROM spa.payment "
    f"WHERE tenant_id = {CURRENT_TENANT} AND id = ANY(CAST(:ids AS uuid[])) "
    "AND period <= :as_of "
    'ORDER BY payment_date, period, record_number, CAST(id AS text) COLLATE "C"'
)
_LOCK = text(
    "SELECT id, status, version, head_run_id, digest FROM spa.anomaly_case "
    f"WHERE id = :c AND tenant_id = {CURRENT_TENANT} FOR UPDATE"
)
_NOW = text("SELECT clock_timestamp()")
_HEAD_CURRENT = text(
    "SELECT EXISTS (SELECT 1 FROM spa.anomaly_evidence_state() e "
    "WHERE e.run_id = :r AND e.state = 'CURRENT')"
)
_FIND = text(
    "SELECT id, case_id, request_digest FROM spa.anomaly_decision "
    "WHERE actor_directory = :tid AND actor_oid = :oid AND idempotency_key = :key "
    f"AND tenant_id = {CURRENT_TENANT}"
)
_INSERT_DECISION = text(
    "INSERT INTO spa.anomaly_decision (tenant_id, id, case_id, case_version, head_run_id, "
    "digest, decision, actor_directory, actor_oid, actor_pseudonym, actor_role, label_source, "
    "label_kind, rule_fingerprint, idempotency_key, request_digest) VALUES (:t, :id, :c, :v, "
    ":r, :dg, :d, :tid, :oid, :ps, 'assurance_analyst', 'HUMAN_REVIEW', "
    "'WORKFLOW_DISPOSITION', :fp, :key, :digest) "
    "ON CONFLICT (tenant_id, actor_directory, actor_oid, idempotency_key) DO NOTHING "
    "RETURNING id"
)
_TRANSITION = text(
    "UPDATE spa.anomaly_case SET status = :s, version = version + 1, "
    "updated_at = clock_timestamp() WHERE id = :c AND version = :v "
    f"AND tenant_id = {CURRENT_TENANT}"
)
_DECISION = text(
    "SELECT decision, final FROM spa.anomaly_decision "
    f"WHERE id = :d AND tenant_id = {CURRENT_TENANT}"
)
# The same event as a duplicate case decision, on the anomaly case.
_HUMAN_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, reason, before_state, after_state) VALUES (:t, 'HUMAN', :ps, :a, "
    "'anomaly_case', :c, :outcome, :reason, :before, :after)"
)
# Distinct flagged payments after dissolution in each target's latest run, and whether
# every month with a current version has a current run.
_POST_DISSOLUTION = text(
    "WITH e AS (SELECT * FROM spa.anomaly_evidence_state()), "
    "f AS (SELECT f.amount, f.credit_unresolved FROM spa.anomaly_flag f JOIN e "
    " ON e.run_id = f.run_id WHERE f.kind = 'POST_DISSOLUTION') "
    "SELECT (SELECT count(*) FROM e) AS targets, "
    "(SELECT count(*) FROM e WHERE e.state <> 'CURRENT') AS not_current, "
    # Cast, so no flags still reads as money (0.00), not a bare 0.
    "(SELECT CAST(coalesce(sum(amount), 0) AS numeric(19,2)) FROM f) AS gross, "
    "(SELECT count(*) FROM f) AS payments, "
    "(SELECT count(*) FROM f WHERE credit_unresolved) AS unresolved"
)
_RETRY_STATES: Final = frozenset({"55P03", "57014", "40P01", "40001"})
_NOT_CURRENT: Final = "decision must cite the case as it stands on current evidence"


async def _post_dissolution(connection: AsyncConnection) -> PostDissolution:
    """Return the value of payments after dissolution, shown only when current.

    Args:
        connection (AsyncConnection): The request's authorized transaction.

    Returns:
        PostDissolution: Gross value and counts, or nulls with ``current`` false when a
        month lacks a run or a run's evidence moved on.
    """
    r = (await connection.execute(_POST_DISSOLUTION)).one()
    if int(r.targets) == 0 or int(r.not_current) > 0:
        return PostDissolution(None, None, None, current=False)
    return PostDissolution(f"{r.gross:f}", int(r.payments), int(r.unresolved), True)


def _summary(r: Any) -> AnomalySummary:
    return AnomalySummary(
        r.id, r.payment_id, r.source, r.period, r.payment_date, r.supplier_name, r.status,
        r.severity, tuple(r.kinds), f"{r.amount:f}",
        None if r.exposure is None else f"{r.exposure:f}", bool(r.credit_unresolved),
        bool(r.evidence_current), int(r.version), r.card_payment,
    )  # fmt: skip


def _json(value: Any) -> Any:
    # The driver may decode json itself; accept either form.
    return json.loads(value) if isinstance(value, str | bytes) else value


class PostgresAnomalyCases:
    """Anomaly case reads and decisions on the API role's authorized connection."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Keep the connection.

        Args:
            connection (AsyncConnection): The request's transaction, its context set.
        """
        self._connection = connection

    async def _run(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        # Foreseeable refusals in the decision path become their codes, never a 500.
        try:
            return await self._connection.execute(statement, params or {})
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) in _RETRY_STATES:
                raise RetryLaterError("lock wait or timeout") from None
            if _NOT_CURRENT in str(exc.orig):
                raise EvidenceNotCurrentError("evidence not current") from None
            raise

    async def list_cases(
        self,
        status: Sequence[str],
        kind: str | None,
        severity: str | None,
        limit: int,
        after: Position | None,
    ) -> list[AnomalySummary]:
        """Return a page of cases, highest severity and amount first.

        Args:
            status (Sequence[str]): Statuses.
            kind (str | None): Only cases flagged by this rule.
            severity (str | None): A severity filter.
            limit (int): Rows to read.
            after (Position | None): The keyset position.

        Returns:
            list[AnomalySummary]: The rows.
        """
        rank, amount, last = after if after else (None, None, None)
        rows = await self._connection.execute(
            _LIST,
            {"statuses": list(status), "kind": kind, "severity": severity, "rank": rank,
             "amount": amount, "after": last, "limit": limit},
        )  # fmt: skip
        return [_summary(r) for r in rows]

    async def post_dissolution(self) -> PostDissolution:
        """Return the value of payments after dissolution, shown only when current.

        Returns:
            PostDissolution: Gross value and counts, or nulls with ``current`` false.
        """
        return await _post_dissolution(self._connection)

    async def gap_counts(self) -> dict[str, int]:
        """Return rows not evaluated by ``KIND.REASON``, over each target's latest run.

        Returns:
            dict[str, int]: The counts; empty before any run.
        """
        rows = await self._connection.execute(_GAPS)
        return {r.key: r.n for r in rows}

    async def detail(self, case_id: UUID) -> AnomalyDetail | None:
        """Return one case with its rule outcomes and latest decisions.

        Args:
            case_id (UUID): The case.

        Returns:
            AnomalyDetail | None: None if not visible.
        """
        r = (await self._connection.execute(_DETAIL, {"c": case_id})).first()
        if r is None:
            return None
        outcomes = _json(r.outcomes) or []
        # The history's payment ids are shown as dated rows, not as rule evidence.
        rules = tuple(
            RuleView(o["kind"], o["verdict"], o["gap"],
                     {k: str(v) for k, v in o["evidence"].items() if k != "payments"})
            for o in outcomes
        )  # fmt: skip
        decisions = tuple(
            AnomalyDecisionView(
                UUID(d["id"]), d["decision"], d["final"], d["case_version"], d["actor_role"],
                d["decided_at"],
            )
            for d in _json(r.decisions)
        )  # fmt: skip
        history = await self._history(outcomes)
        return AnomalyDetail(
            _summary(r), r.head_run_id, r.reversal, r.credit_id, rules, decisions, history
        )

    async def _history(self, outcomes: list[dict[str, Any]]) -> tuple[HistoryPayment, ...]:
        found: dict[str, Any] = next(
            (o["evidence"] for o in outcomes if o["kind"] == "UNUSUAL_AMOUNT"), {}
        )
        ids = [UUID(i) for i in str(found.get("payments", "")).split(",") if i]
        if not ids:
            return ()
        as_of = date.fromisoformat(f"{found['as_of']}-01")
        rows = await self._connection.execute(_HISTORY, {"ids": ids, "as_of": as_of})
        return tuple(
            HistoryPayment(h.id, h.payment_date, f"{h.amount:f}", h.card_payment) for h in rows
        )

    async def lock_case(self, case_id: UUID) -> LockedAnomaly | None:
        """Lock the case row ``FOR UPDATE``.

        Args:
            case_id (UUID): The case.

        Returns:
            LockedAnomaly | None: None if not visible.
        """
        r = (await self._run(_LOCK, {"c": case_id})).first()
        return (
            None if r is None else LockedAnomaly(r.id, r.status, r.version, r.head_run_id, r.digest)
        )

    async def now(self) -> datetime:
        """Return the database clock now.

        Returns:
            datetime: ``clock_timestamp()``.
        """
        found: datetime = (await self._connection.execute(_NOW)).scalar_one()
        return found

    async def find_decision(self, directory: UUID, oid: UUID, key: UUID) -> StoredDecision | None:
        """Return the person's decision recorded under this key, if any.

        Args:
            directory (UUID): The person's directory (tid).
            oid (UUID): The person's object id.
            key (UUID): The idempotency key.

        Returns:
            StoredDecision | None: The decision.
        """
        r = (await self._run(_FIND, {"tid": directory, "oid": oid, "key": key})).first()
        return None if r is None else StoredDecision(r.id, r.case_id, r.request_digest)

    async def head_current(self, head_run_id: UUID) -> bool:
        """Return whether the run is current evidence.

        Args:
            head_run_id (UUID): The case's head run.

        Returns:
            bool: True when ``spa.anomaly_evidence_state()`` marks it ``CURRENT``.
        """
        return bool((await self._run(_HEAD_CURRENT, {"r": head_run_id})).scalar())

    async def insert_decision(self, row: dict[str, object]) -> None:
        """Insert the decision.

        Args:
            row (dict[str, object]): Its values.

        Raises:
            DuplicateKeyError: Another request committed the same key first.
        """
        if (await self._run(_INSERT_DECISION, row)).first() is None:
            raise DuplicateKeyError

    async def transition(self, case_id: UUID, status: str, expected_version: int) -> int:
        """Move the case by exactly one version to the decision's status.

        Args:
            case_id (UUID): The case.
            status (str): Its new status.
            expected_version (int): The locked version.

        Returns:
            int: Rows changed (1, or 0 if it had moved).
        """
        result = await self._run(_TRANSITION, {"c": case_id, "s": status, "v": expected_version})
        return int(result.rowcount)

    async def decision(self, decision_id: UUID) -> tuple[str, bool] | None:
        """Return a decision's code and finality.

        Args:
            decision_id (UUID): The decision.

        Returns:
            tuple[str, bool] | None: Code and finality, or None if not visible.
        """
        r = (await self._run(_DECISION, {"d": decision_id})).first()
        return None if r is None else (r.decision, bool(r.final))

    async def audit(
        self,
        tenant_id: UUID,
        pseudonym: str,
        action: str,
        case_id: UUID,
        reason: str,
        before: str | None,
        after: str | None,
        outcome: str = "SUCCEEDED",
    ) -> None:
        """Append the person's action to the audit log.

        Args:
            tenant_id (UUID): The tenant.
            pseudonym (str): The person's pseudonym.
            action (str): ``case.decided``, ``case.queried`` or ``case.decision_refused``.
            case_id (UUID): The anomaly case.
            reason (str): A lower-case code.
            before (str | None): The status before.
            after (str | None): The status after.
            outcome (str): ``SUCCEEDED`` or ``REFUSED``.
        """
        await self._run(
            _HUMAN_AUDIT,
            {"t": tenant_id, "ps": pseudonym, "a": action, "c": case_id, "outcome": outcome,
             "reason": reason, "before": before, "after": after},
        )  # fmt: skip
