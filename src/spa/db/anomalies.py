"""PostgreSQL store for payment anomalies, as the worker (SPA-16).

Reads are short transactions under the tenant's service context. The write is one
transaction that takes every scope slot's period lock in canonical order (as detection
publishes), re-checks every pin and the target's cases, then writes the run, its flags
and the case changes. A run with the same pins already committed writes nothing.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app import anomalies as run
from spa.app import duplicates as detection
from spa.db.duplicates import _TARGET, BATCH, PostgresDuplicateStore, _atomic, _snapshot
from spa.db.outbox import bounded
from spa.db.screening import PostgresCompanyStore
from spa.db.source_scope import lock_period, require_active, use_tenant
from spa.domain import anomalies as anom
from spa.domain import anomaly_cases as ac
from spa.domain import duplicates as dup
from spa.domain.cases import unstored_reversal

# The target's latest sealed duplicate run, as evidence currency checks it, and only
# while its whole snapshot is current.
_DUP_RUN = text(
    "SELECT d.id FROM spa.duplicate_run d JOIN spa.duplicate_run_seal x "
    "ON x.tenant_id = d.tenant_id AND x.run_id = d.id "
    "WHERE d.tenant_id = :t AND d.source = :s AND d.period = :p "
    "AND EXISTS (SELECT 1 FROM spa.duplicate_current_run c WHERE c.tenant_id = d.tenant_id "
    "  AND c.run_id = d.id AND c.manifest_id = :m AND c.rule_fingerprint = :fp) "
    "AND d.id = (SELECT d2.id FROM spa.duplicate_run d2 JOIN spa.duplicate_run_seal x2 "
    "  ON x2.tenant_id = d2.tenant_id AND x2.run_id = d2.id WHERE d2.tenant_id = :t "
    "  AND d2.source = :s AND d2.period = :p ORDER BY x2.sealed_at DESC, d2.id DESC LIMIT 1)"
)
_WATERMARK = text(
    "SELECT greatest((SELECT max(created_at) FROM spa.supplier_company WHERE tenant_id = :t), "
    "(SELECT max(checked_at) FROM spa.company_check WHERE tenant_id = :t)) AS at, "
    "(SELECT count(*) FROM spa.supplier_company WHERE tenant_id = :t) "
    "+ (SELECT count(*) FROM spa.company_check WHERE tenant_id = :t) AS n"
)
# Each supplier's current link and the latest profile read of its number since.
_COMPANY_KEYS = text(
    "SELECT l.supplier_id, l.version, l.profile_check_id, "
    "(SELECT c.id FROM spa.company_check c WHERE c.tenant_id = l.tenant_id "
    "  AND c.supplier_id = l.supplier_id AND c.kind = 'PROFILE' AND c.query = l.company_number "
    "  ORDER BY c.checked_at DESC, c.id LIMIT 1) AS recheck "
    "FROM (SELECT DISTINCT ON (supplier_id) tenant_id, supplier_id, version, profile_check_id, "
    "      company_number FROM spa.supplier_company WHERE tenant_id = :t "
    "      ORDER BY supplier_id, version DESC) l"
)
_CURRENT = text(
    "SELECT id FROM spa.anomaly_run WHERE tenant_id = :t AND manifest_id = :m "
    "AND rule_fingerprint = :fp AND dup_run_id = :d AND snapshot_digest = :sd "
    "AND company_digest = :cd"
)
_SOURCE_ROWS = text("SELECT count(*) FROM spa.payment WHERE tenant_id = :t AND manifest_id = :m")
_REVERSALS = text(
    "SELECT payment_id, status, credit_payment_id FROM spa.duplicate_reversal "
    "WHERE tenant_id = :t AND run_id = :r"
)
_DUP_SLOTS = text(
    "SELECT period, state FROM spa.duplicate_run_slot WHERE tenant_id = :t AND run_id = :r"
)
_PROFILES = text(
    "SELECT id, company_number, incorporated_on, dissolved_on, raw_status, checked_at "
    "FROM spa.company_check WHERE tenant_id = :t AND id = ANY(:ids) AND kind = 'PROFILE' "
    "AND outcome = 'FOUND'"
)
_CASES = (
    "SELECT id, payment_id, source, period, status, version, digest FROM spa.anomaly_case "
    "WHERE tenant_id = :t AND source = :s AND period = :p"
)
_INSERT_RUN = text(
    "INSERT INTO spa.anomaly_run (tenant_id, id, manifest_id, source, period, rule_version, "
    "rule_fingerprint, dup_run_id, slots, snapshot_digest, company_digest, company_watermark, "
    "company_rows, counts, outcome) VALUES (:t, :id, :m, :s, :p, :rule, :fp, :d, "
    "CAST(:slots AS jsonb), :sd, :cd, :w, :n, CAST(:counts AS jsonb), 'EVALUATED') "
    "ON CONFLICT DO NOTHING RETURNING id"
)
_INSERT_FLAG = text(
    "INSERT INTO spa.anomaly_flag (tenant_id, id, run_id, payment_id, kind, severity, "
    "outcomes, reversal, credit_id, amount, digest, exposure, credit_unresolved) VALUES (:t, "
    ":id, :r, :p, :kind, :sev, CAST(:outcomes AS jsonb), :rev, :credit, :amount, :digest, "
    ":exposure, :unresolved)"
)
_INSERT_CASE = text(
    "INSERT INTO spa.anomaly_case (tenant_id, id, case_key, payment_id, source, period, status, "
    "version, head_run_id, digest, kinds, severity, exposure, credit_unresolved) VALUES (:t, "
    ":id, :key, :p, :s, :per, 'REVIEW_REQUIRED', 1, :r, :digest, CAST(:kinds AS text[]), :sev, "
    ":exposure, :unresolved)"
)
_MOVE_HEAD = text(
    "UPDATE spa.anomaly_case SET head_run_id = :r, updated_at = clock_timestamp() "
    "WHERE tenant_id = :t AND id = :id"
)
_NEW_VERSION = text(
    "UPDATE spa.anomaly_case SET status = 'REVIEW_REQUIRED', version = version + 1, "
    "head_run_id = :r, digest = :digest, kinds = CAST(:kinds AS text[]), severity = :sev, "
    "exposure = :exposure, credit_unresolved = :unresolved, updated_at = clock_timestamp() "
    "WHERE tenant_id = :t AND id = :id"
)
_SUPERSEDE = text(
    "UPDATE spa.anomaly_case SET status = 'SUPERSEDED', version = version + 1, "
    "head_run_id = :r, updated_at = clock_timestamp() WHERE tenant_id = :t AND id = :id"
)
_BACKLOG = text(
    "SELECT c.manifest_id FROM spa.duplicate_current_run c WHERE c.tenant_id = :t "
    "AND c.rule_fingerprint = :fp AND NOT EXISTS (SELECT 1 FROM spa.anomaly_evidence_state() e "
    "  JOIN spa.anomaly_run ar ON ar.tenant_id = c.tenant_id AND ar.id = e.run_id "
    "  WHERE ar.manifest_id = c.manifest_id AND e.state = 'CURRENT') "
    "ORDER BY c.period, c.source LIMIT :limit"
)


def company_digest(keys: Sequence[Any], watermark: datetime | None, rows: int) -> str:
    """Return the company-evidence digest: links, profile checks, re-checks, watermark.

    Args:
        keys (Sequence[Any]): Rows of (supplier_id, version, profile_check_id, recheck).
        watermark (datetime | None): The latest link or check time in the tenant.
        rows (int): How many link and check rows the tenant has.

    Returns:
        str: SHA-256, hex.
    """
    fields: list[str | None] = [
        "anomaly-company/1",
        None if watermark is None else watermark.isoformat(),
        str(rows),
    ]
    for k in sorted(keys, key=lambda k: str(k.supplier_id)):
        fields += [str(k.supplier_id), str(k.version), _opt(k.profile_check_id), _opt(k.recheck)]
    return hashlib.sha256(b"".join(dup.field_bytes(v) for v in fields)).hexdigest()


def _opt(value: object | None) -> str | None:
    return None if value is None else str(value)


def slots_json(slots: Sequence[dup.Slot]) -> str:
    """Return the recorded scope slots, as ``spa.anomaly_evidence_state()`` reads them.

    Args:
        slots (Sequence[dup.Slot]): The snapshot.

    Returns:
        str: A JSON array of period, state, version and, when resolved, the supplier
        rule's fingerprint.
    """
    return json.dumps(
        [
            {
                "period": s.period.isoformat(),
                "state": s.state.value,
                "manifest_id": _opt(s.manifest_id),
                "rule_fingerprint": (
                    s.rule_fingerprint if s.state is dup.SlotState.CURRENT_RESOLVED else None
                ),
            }
            for s in slots
        ]
    )


def _outcomes(outcomes: Sequence[anom.RuleOutcome]) -> str:
    return json.dumps(
        [
            {"kind": o.kind.value, "verdict": o.verdict.value, "gap": _opt(o.gap),
             "evidence": dict(o.evidence)}
            for o in outcomes
        ]
    )  # fmt: skip


async def _company_pins(
    connection: AsyncConnection, tenant_id: UUID
) -> tuple[str, datetime | None, int]:
    mark = (await connection.execute(_WATERMARK, {"t": tenant_id})).one()
    keys = (await connection.execute(_COMPANY_KEYS, {"t": tenant_id})).all()
    rows = int(mark.n)
    return company_digest(keys, mark.at, rows), mark.at, rows


class PostgresAnomalyStore:
    """The worker's anomaly transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine
        self._duplicates = PostgresDuplicateStore(engine)
        self._companies = PostgresCompanyStore(engine)

    async def pins(self, tenant_id: UUID, manifest_id: UUID) -> run.Pins | None:
        """Return the run's pins, or None when the target isn't ready.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The target version.

        Returns:
            run.Pins | None: None without a current resolved target or current dup run.

        Raises:
            VersionNotFoundError: No such version in this tenant.
            TenantInactiveError: The tenant isn't ACTIVE.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            target = (
                await connection.execute(_TARGET, {"t": tenant_id, "id": manifest_id})
            ).first()
            if target is None:
                raise run.VersionNotFoundError
            policy = dup.POLICIES.get(target.source)
            if policy is None:
                return None
            periods = anom.scope(policy, target.period)
            slots = tuple(await _snapshot(connection, tenant_id, target.source, periods))
            mine = next(s for s in slots if s.period == target.period)
            if mine.state is not dup.SlotState.CURRENT_RESOLVED or mine.manifest_id != manifest_id:
                return None
            params = {"t": tenant_id, "s": target.source, "p": target.period, "m": manifest_id,
                      "fp": dup.EXPECTED_FINGERPRINT}  # fmt: skip
            dup_run = (await connection.execute(_DUP_RUN, params)).scalar()
            if dup_run is None:
                return None
            digest, watermark, rows = await _company_pins(connection, tenant_id)
        return run.Pins(
            manifest_id, target.source, target.period, dup_run, slots,
            dup.snapshot_digest(target.source, slots), digest, watermark, rows,
            anom.fingerprint(),
        )  # fmt: skip

    async def current(self, tenant_id: UUID, pins: run.Pins) -> UUID | None:
        """Return the committed run with exactly these pins, if any.

        Args:
            tenant_id (UUID): The tenant.
            pins (run.Pins): The pins.

        Returns:
            UUID | None: The run.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            found = await connection.execute(_CURRENT, _identity(tenant_id, pins))
            return found.scalar()

    async def inputs(self, tenant_id: UUID, pins: run.Pins) -> run.Inputs:
        """Read every current scope slot's rows, the reversals and the company evidence.

        Args:
            tenant_id (UUID): The tenant.
            pins (run.Pins): The pins.

        Returns:
            run.Inputs: What the run evaluates.

        Raises:
            StalePinsError: A pinned version stopped reconciling.
        """
        rows: list[dup.Row] = []
        try:
            for slot in pins.slots:
                if slot.state is dup.SlotState.CURRENT_RESOLVED and slot.manifest_id is not None:
                    read = await self._duplicates.read_version(tenant_id, slot.manifest_id, None)
                    rows.extend(read.rows)
        except detection.StalePinsError:
            raise run.StalePinsError from None
        policy = dup.POLICIES[pins.source]
        targets = [r for r in rows if r.period == pins.period]
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            version = {"t": tenant_id, "m": pins.manifest_id}
            source_rows = int((await connection.execute(_SOURCE_ROWS, version)).scalar() or 0)
            dup_run = {"t": tenant_id, "r": pins.dup_run_id}
            stored = {r.payment_id: r for r in await connection.execute(_REVERSALS, dup_run)}
            dup_slots = [
                dup.Slot(r.period, dup.SlotState(r.state))
                for r in await connection.execute(_DUP_SLOTS, dup_run)
            ]
        reversals: dict[UUID, tuple[dup.Reversal, UUID | None]] = {}
        for r in targets:
            if r.amount <= 0:
                continue
            found = stored.get(r.id)
            if found is None:
                reversals[r.id] = (unstored_reversal(policy, r, dup_slots), None)
            else:
                reversals[r.id] = (dup.Reversal(found.status), found.credit_payment_id)
        companies = await self._company_evidence(tenant_id, {r.supplier for r in targets})
        return run.Inputs(tuple(rows), reversals, companies, source_rows)

    async def _company_evidence(
        self, tenant_id: UUID, targets: set[UUID]
    ) -> dict[UUID, anom.CompanyEvidence]:
        suppliers = await self._companies.suppliers(tenant_id)
        links = await self._companies.links(tenant_id)
        latest = await self._companies.latest(tenant_id)
        ids = [
            link.profile_check_id
            for s, link in links.items()
            if s in targets and link.linked and link.profile_check_id is not None
        ]
        profiles: dict[UUID, run.ProfileRow] = {}
        if ids:
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                for r in await connection.execute(_PROFILES, {"t": tenant_id, "ids": ids}):
                    profiles[r.id] = run.ProfileRow(
                        r.id, r.company_number, r.incorporated_on, r.dissolved_on, r.raw_status,
                        r.checked_at,
                    )  # fmt: skip
        return run.company_evidence(suppliers, links, latest, profiles, targets)

    async def cases(self, tenant_id: UUID, source: str, period: date) -> list[ac.ExistingCase]:
        """Return the target's stored cases.

        Args:
            tenant_id (UUID): The tenant.
            source (str): The source.
            period (date): The month.

        Returns:
            list[ac.ExistingCase]: Every case whose payment is in the target.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            found = await connection.execute(
                text(_CASES), {"t": tenant_id, "s": source, "p": period}
            )
            return [_existing(r) for r in found]

    async def write(
        self,
        tenant_id: UUID,
        pins: run.Pins,
        evaluation: anom.Evaluation,
        contents: Mapping[UUID, ac.CaseContent],
        plan: run.Plan,
        existing: Sequence[ac.ExistingCase],
        counts: Mapping[str, int],
    ) -> UUID:
        """Re-check the pins and cases under the period locks; write everything.

        Args:
            tenant_id (UUID): The tenant.
            pins (run.Pins): The pins read before the run.
            evaluation (anom.Evaluation): The evaluation.
            contents (Mapping[UUID, ac.CaseContent]): Case content per flagged payment.
            plan (run.Plan): The case changes.
            existing (Sequence[ac.ExistingCase]): The cases the plan was made from.
            counts (Mapping[str, int]): The run's counts.

        Returns:
            UUID: The run written, or the identical run a racing writer committed first.

        Raises:
            StalePinsError: A pin or a case changed (rolled back).
            TenantInactiveError: The tenant isn't ACTIVE (rolled back).
        """

        async def work(connection: AsyncConnection) -> UUID:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            for slot in pins.slots:  # oldest first: canonical order
                await lock_period(connection, tenant_id, pins.source, slot.period)
            await _recheck(connection, tenant_id, pins, existing)
            run_id = uuid4()
            params = {
                **_identity(tenant_id, pins), "id": run_id, "s": pins.source, "p": pins.period,
                "rule": anom.RULE_VERSION, "slots": slots_json(pins.slots),
                "w": pins.company_watermark, "n": pins.company_rows,
                "counts": json.dumps(dict(counts), sort_keys=True),
            }  # fmt: skip
            if (await connection.execute(_INSERT_RUN, params)).first() is None:
                found: UUID = (
                    await connection.execute(_CURRENT, _identity(tenant_id, pins))
                ).scalar_one()
                return found
            await _insert_flags(connection, tenant_id, run_id, evaluation, contents)
            await _apply(connection, tenant_id, run_id, plan, existing)
            return run_id

        try:
            return await _atomic(self._engine, work)
        except detection.StalePinsError:
            raise run.StalePinsError from None

    async def backlog(self, tenant_id: UUID, limit: int) -> list[UUID]:
        """Return targets with a current dup run and no current anomaly run.

        Args:
            tenant_id (UUID): The tenant.
            limit (int): At most this many.

        Returns:
            list[UUID]: Manifest ids, oldest period first.
        """
        params = {"t": tenant_id, "fp": dup.EXPECTED_FINGERPRINT, "limit": limit}
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            return [r.manifest_id for r in await connection.execute(_BACKLOG, params)]


def _identity(tenant_id: UUID, pins: run.Pins) -> dict[str, Any]:
    return {
        "t": tenant_id, "m": pins.manifest_id, "fp": pins.rule_fingerprint, "d": pins.dup_run_id,
        "sd": pins.snapshot_digest, "cd": pins.company_digest,
    }  # fmt: skip


def _existing(r: Any) -> ac.ExistingCase:
    return ac.ExistingCase(
        r.id, r.payment_id, r.source, r.period, ac.CaseStatus(r.status), r.version, r.digest
    )


async def _recheck(
    connection: AsyncConnection,
    tenant_id: UUID,
    pins: run.Pins,
    existing: Sequence[ac.ExistingCase],
) -> None:
    periods = [s.period for s in pins.slots]
    if tuple(await _snapshot(connection, tenant_id, pins.source, periods)) != pins.slots:
        raise detection.StalePinsError
    params = {"t": tenant_id, "s": pins.source, "p": pins.period, "m": pins.manifest_id,
              "fp": dup.EXPECTED_FINGERPRINT}  # fmt: skip
    if (await connection.execute(_DUP_RUN, params)).scalar() != pins.dup_run_id:
        raise detection.StalePinsError
    company = (pins.company_digest, pins.company_watermark, pins.company_rows)
    if await _company_pins(connection, tenant_id) != company:
        raise detection.StalePinsError
    locked = await connection.execute(
        text(_CASES + " FOR UPDATE"), {"t": tenant_id, "s": pins.source, "p": pins.period}
    )
    if sorted(map(_existing, locked), key=str) != sorted(existing, key=str):
        raise detection.StalePinsError


async def _insert_flags(
    connection: AsyncConnection,
    tenant_id: UUID,
    run_id: UUID,
    evaluation: anom.Evaluation,
    contents: Mapping[UUID, ac.CaseContent],
) -> None:
    batch: list[dict[str, Any]] = []
    for f in evaluation.flags:
        c = contents[f.payment.id]
        dissolved = f.kind is anom.Kind.POST_DISSOLUTION
        batch.append(
            {
                "t": tenant_id, "id": uuid4(), "r": run_id, "p": f.payment.id,
                "kind": f.kind.value, "sev": f.severity.value,
                "outcomes": _outcomes(evaluation.outcomes[f.payment.id]),
                "rev": _opt(c.reversal), "credit": c.credit_id, "amount": c.amount,
                "digest": c.digest, "exposure": c.exposure if dissolved else None,
                "unresolved": c.credit_unresolved and dissolved,
            }
        )  # fmt: skip
        if len(batch) == BATCH:
            await connection.execute(_INSERT_FLAG, batch)
            batch = []
    if batch:
        await connection.execute(_INSERT_FLAG, batch)


async def _apply(
    connection: AsyncConnection,
    tenant_id: UUID,
    run_id: UUID,
    plan: run.Plan,
    existing: Sequence[ac.ExistingCase],
) -> None:
    by_payment = {c.payment: c.id for c in existing}
    for change, payment, content in plan:
        base: dict[str, Any] = {"t": tenant_id, "r": run_id}
        if change is ac.Change.SUPERSEDE:
            await connection.execute(_SUPERSEDE, {**base, "id": by_payment[payment]})
            continue
        assert content is not None  # noqa: S101 - only a supersession has none
        if change is ac.Change.MOVE_HEAD:
            await connection.execute(_MOVE_HEAD, {**base, "id": by_payment[payment]})
            continue
        values = {
            **base, "digest": content.digest, "kinds": [k.value for k in content.kinds],
            "sev": content.severity.value, "exposure": content.exposure,
            "unresolved": content.credit_unresolved,
        }  # fmt: skip
        if change is ac.Change.NEW:
            await connection.execute(
                _INSERT_CASE,
                {**values, "id": uuid4(), "key": ac.case_key(tenant_id, payment), "p": payment,
                 "s": content.source, "per": content.period},
            )  # fmt: skip
        else:
            await connection.execute(_NEW_VERSION, {**values, "id": by_payment[payment]})
