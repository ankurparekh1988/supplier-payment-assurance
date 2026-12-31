"""PostgreSQL store for the case build, as the worker.

Short transactions (2 s per statement and lock wait, 10 s overall), each under the
tenant's service context. Reads go per explicit tenant and run, or by id in chunks of
at most 1,000 (R49); every limited read fetches one row more than its limit, so an
over-limit set is refused, never truncated.

Writes take the tenant's exclusive case lock, the same key decisions take shared, so a
decision never interleaves with a build transaction. The start transaction re-checks the
newest generation, the full target set and the open-case state the plan was computed
on; each batch re-checks its fence and pins and writes exactly its planned items and
receipt; the database proves each revision, receipt and the seal.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

import hashlib
from collections.abc import Awaitable, Callable, Iterable, Sequence
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.cases import (
    BuildFencedError,
    BuildInProgressError,
    BuildStart,
    CaseDetail,
    CaseSearch,
    CaseSummary,
    HeadBuild,
    LockedCase,
    PlanStaleError,
    SourceChangedError,
    SourceRef,
    StoredDecision,
    TenantSummary,
)
from spa.app.errors import EvidenceNotCurrentError, RetryLaterError
from spa.app.ingest import CommitUnknownError, TenantInactiveError
from spa.db.outbox import bounded
from spa.db.rls import CURRENT_TENANT
from spa.db.source_scope import require_active, use_tenant
from spa.db.statistics import require_statistics
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from spa.domain.case_plan import CaseCapError, Projection, Supersession, TargetIdentity
from spa.domain.cases import Family, FlagIn, PaymentIn, RevisionContent, RunIn
from spa.domain.sources import source_name
from spa.domain.states import CaseState

CHUNK: Final = 1_000
"""Ids per read statement (R49)."""
_NO_SUPPLIER: Final = UUID(int=0)
"""Case building never reads a member's supplier; ``dup.Row`` needs a value."""
_OPEN: Final = ("REVIEW_REQUIRED", "INCOMPLETE", "SUPERSEDED")

_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_TARGETS = text(
    "SELECT c.source, c.period, CASE WHEN c.version_state = 'CURRENT' AND c.resolved "
    "THEN 'CURRENT_RESOLVED' WHEN c.version_state = 'CURRENT' THEN 'CURRENT_UNRESOLVED' "
    "ELSE c.version_state END AS version_state, c.manifest_id, "
    "CASE WHEN c.version_state = 'CURRENT' AND c.resolved THEN x.rule_fingerprint END AS fp, "
    "(SELECT r.run_id FROM spa.duplicate_current_run r WHERE r.tenant_id = c.tenant_id "
    " AND r.source = c.source AND r.manifest_id = c.manifest_id LIMIT 1) AS run_id "
    "FROM spa.month_supplier_coverage c "
    "LEFT JOIN LATERAL (SELECT x.rule_fingerprint FROM spa.supplier_resolution x "
    " WHERE x.tenant_id = c.tenant_id AND x.manifest_id = c.manifest_id "
    " AND x.rule_version = 'name-norm/1' LIMIT 1) x ON true "
    "WHERE c.tenant_id = :t ORDER BY c.source, c.period LIMIT :limit"
)
_HEAD = text(
    "SELECT b.id, b.generation, b.target_digest, s.build_id IS NOT NULL AS sealed, "
    "clock_timestamp() < b.started_at + make_interval(secs => b.publish_seconds) AS live "
    "FROM spa.case_build b LEFT JOIN spa.case_build_seal s "
    "ON s.tenant_id = b.tenant_id AND s.build_id = b.id "
    "WHERE b.tenant_id = :t ORDER BY b.generation DESC LIMIT 1"
)
_RUN = text(
    "SELECT source, period, manifest_id FROM spa.duplicate_run WHERE tenant_id = :t AND id = :r"
)
_SLOTS = text(
    "SELECT period, state, manifest_id, rule_version, rule_fingerprint "
    "FROM spa.duplicate_run_slot WHERE tenant_id = :t AND run_id = :r ORDER BY period"
)
_REVERSALS = text(
    "SELECT payment_id, status, credit_payment_id FROM spa.duplicate_reversal "
    "WHERE tenant_id = :t AND run_id = :r"
)
_FLAGS = text(
    "SELECT pair_key, rule, earlier_payment_id, later_payment_id, amount, disposition, "
    "reversal_status, credit_payment_id, day_gap, gap_boundary, unaligned, severity, "
    "reference_relation, expense_relation FROM spa.duplicate_flag "
    "WHERE tenant_id = :t AND run_id = :r"
)
_PAYMENTS = text(
    "SELECT id, manifest_id, source, period, record_number, payment_date, amount, reference, "
    "expense_type FROM spa.payment WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[]))"
)
_OWNERS = text(
    "SELECT credit_payment_id, payment_id FROM spa.duplicate_reversal "
    "WHERE tenant_id = :t AND run_id = ANY(CAST(:runs AS uuid[])) "
    "AND credit_payment_id = ANY(CAST(:ids AS uuid[])) AND status = 'MATCHED'"
)
_OPEN_CASES = text(
    "SELECT c.id, c.case_key, c.family, c.status, c.version, c.revision_no, c.superseded_by, "
    "v.digest, p.payment_date, p.period, p.record_number, p.id AS anchor "
    "FROM spa.review_case c JOIN spa.case_revision v ON v.tenant_id = c.tenant_id "
    "AND v.case_id = c.id AND v.revision_no = c.revision_no "
    "JOIN spa.payment p ON p.tenant_id = v.tenant_id AND p.id = v.anchor_payment_id "
    "WHERE c.tenant_id = :t AND c.status IN ('REVIEW_REQUIRED', 'INCOMPLETE', 'SUPERSEDED') "
    "ORDER BY c.id LIMIT :limit"
)
_CASE_STATE = text(
    "SELECT id, status, version, revision_no, superseded_by FROM spa.review_case "
    "WHERE tenant_id = :t AND status IN ('REVIEW_REQUIRED', 'INCOMPLETE', 'SUPERSEDED') "
    "ORDER BY id LIMIT :limit"
)
_MEMBERS = text(
    "SELECT p.case_id, p.payment_id FROM spa.case_payment p "
    "JOIN unnest(CAST(:cases AS uuid[]), CAST(:revs AS integer[])) AS u (c, r) "
    "ON p.case_id = u.c AND p.revision_no = u.r WHERE p.tenant_id = :t"
)
_LINKED = text(
    "SELECT case_id, related_case_id FROM spa.case_link "
    "WHERE tenant_id = :t AND case_id = ANY(CAST(:cases AS uuid[]))"
)
# At most :cap decided revisions per payment (one final decision per case): the read
# stops one past the limit instead of fetching a payment's whole history.
_DECIDED = text(
    "SELECT u.id AS payment_id, h.case_id, h.revision_no "
    "FROM unnest(CAST(:ids AS uuid[])) AS u (id) CROSS JOIN LATERAL ("
    "SELECT d.case_id, d.revision_no FROM spa.case_payment p "
    "JOIN spa.review_decision d ON d.tenant_id = p.tenant_id AND d.case_id = p.case_id "
    "AND d.revision_no = p.revision_no AND d.final "
    "WHERE p.tenant_id = :t AND p.payment_id = u.id LIMIT :cap) h"
)
_DECIDED_CASES = text(
    "SELECT c.id, c.case_key, c.family, v.digest, b.generation FROM spa.review_case c "
    "JOIN unnest(CAST(:cases AS uuid[]), CAST(:revs AS integer[])) AS u (c, r) ON c.id = u.c "
    "JOIN spa.case_revision v ON v.tenant_id = c.tenant_id AND v.case_id = c.id "
    "AND v.revision_no = u.r "
    "JOIN spa.review_decision d ON d.tenant_id = c.tenant_id AND d.case_id = c.id AND d.final "
    "JOIN spa.case_build b ON b.tenant_id = d.tenant_id AND b.id = d.build_id "
    "WHERE c.tenant_id = :t"
)
_FENCE = text(
    "SELECT b.generation = (SELECT max(x.generation) FROM spa.case_build x "
    " WHERE x.tenant_id = b.tenant_id) AS newest, "
    "clock_timestamp() < b.started_at + make_interval(secs => b.publish_seconds) AS live, "
    "b.target_digest FROM spa.case_build b WHERE b.tenant_id = :t AND b.id = :b"
)
_LOCK_CASES = text(
    "SELECT id, status, version, revision_no FROM spa.review_case "
    "WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"
)
_INSERT_BUILD = text(
    "INSERT INTO spa.case_build (tenant_id, id, generation, publish_seconds, target_digest, "
    "case_state_digest, plan_digest, targets, batches, projections, new_cases, revisions, "
    "links, supersessions) VALUES (:t, :id, :generation, :seconds, :target_digest, "
    ":case_state_digest, :plan_digest, :targets, :batches, :projections, :new_cases, "
    ":revisions, :links, :supersessions)"
)
_INSERT_TARGETS = text(
    "INSERT INTO spa.case_build_target (tenant_id, build_id, source, period, version_state, "
    "manifest_id, resolution_fingerprint, run_id) SELECT :t, :b, u.s, u.p, u.st, u.m, u.fp, u.r "
    "FROM unnest(CAST(:sources AS text[]), CAST(:periods AS date[]), CAST(:states AS text[]), "
    "CAST(:manifests AS uuid[]), CAST(:fps AS text[]), CAST(:runs AS uuid[])) "
    "AS u (s, p, st, m, fp, r)"
)
_INSERT_PLAN = text(
    "INSERT INTO spa.case_build_batch_plan (tenant_id, build_id, batch_no, kind, items, rows, "
    "items_digest) SELECT :t, :b, u.n, u.k, u.i, u.r, u.d FROM unnest(CAST(:nos AS integer[]), "
    "CAST(:kinds AS text[]), CAST(:items AS integer[]), CAST(:rows AS integer[]), "
    "CAST(:digests AS text[])) AS u (n, k, i, r, d)"
)
_INSERT_CASES = text(
    "INSERT INTO spa.review_case (tenant_id, id, case_key, case_type, family, status, version, "
    "revision_no, origin_case_id, created_build_id, restricted_class) "
    "SELECT :t, u.id, u.k, 'DUPLICATE', u.f, u.st, 1, 1, u.o, :b, 'STANDARD' "
    "FROM unnest(CAST(:ids AS uuid[]), CAST(:keys AS text[]), CAST(:families AS text[]), "
    "CAST(:statuses AS text[]), CAST(:origins AS uuid[])) AS u (id, k, f, st, o)"
)
_INSERT_REVISIONS = text(
    "INSERT INTO spa.case_revision (tenant_id, case_id, revision_no, family, build_id, "
    "anchor_payment_id, grouping_key, amount, n, m, candidate_flags, suppressed_flags, "
    "severity, reasons, exposure, digest, restricted_class) "
    "SELECT :t, u.c, u.r, u.f, :b, u.a, u.g, u.amount, u.n, u.m, u.cf, u.sf, u.sev, "
    "CASE WHEN u.reasons = '' THEN '{}'::text[] ELSE string_to_array(u.reasons, ',') END, "
    "u.e, u.d, 'STANDARD' FROM unnest(CAST(:cases AS uuid[]), CAST(:revs AS integer[]), "
    "CAST(:families AS text[]), CAST(:anchors AS uuid[]), CAST(:keys AS text[]), "
    "CAST(:amounts AS numeric[]), CAST(:ns AS integer[]), CAST(:ms AS integer[]), "
    "CAST(:cfs AS integer[]), CAST(:sfs AS integer[]), CAST(:severities AS text[]), "
    "CAST(:reasons AS text[]), CAST(:exposures AS numeric[]), CAST(:digests AS text[])) "
    "AS u (c, r, f, a, g, amount, n, m, cf, sf, sev, reasons, e, d)"
)
_INSERT_FLAGS = text(
    "INSERT INTO spa.case_flag (tenant_id, case_id, revision_no, family, run_id, pair_key, rule, "
    "earlier_payment_id, later_payment_id, disposition, reversal_status, credit_payment_id, "
    "severity, restricted_class) SELECT :t, u.c, u.r, u.f, u.run, u.k, u.rule, u.e, u.l, u.d, "
    "u.st, u.cr, u.sev, 'STANDARD' FROM unnest(CAST(:cases AS uuid[]), "
    "CAST(:revs AS integer[]), CAST(:families AS text[]), CAST(:runs AS uuid[]), "
    "CAST(:keys AS text[]), CAST(:rules AS text[]), CAST(:earlier AS uuid[]), "
    "CAST(:later AS uuid[]), CAST(:dispositions AS text[]), CAST(:statuses AS text[]), "
    "CAST(:credits AS uuid[]), CAST(:severities AS text[])) "
    "AS u (c, r, f, run, k, rule, e, l, d, st, cr, sev)"
)
_INSERT_LINES = text(
    "INSERT INTO spa.case_payment (tenant_id, case_id, revision_no, family, payment_id, role, "
    "gross, target_run_id, reversal_source, reversal_row_run_id, reversal_status, "
    "credit_payment_id, contribution, restricted_class) SELECT :t, u.c, u.r, u.f, u.p, u.role, "
    "u.g, u.run, u.src, CASE WHEN u.src = 'ROW' THEN u.run END, u.st, u.cr, u.contribution, "
    "'STANDARD' FROM unnest(CAST(:cases AS uuid[]), CAST(:revs AS integer[]), "
    "CAST(:families AS text[]), CAST(:payments AS uuid[]), CAST(:roles AS text[]), "
    "CAST(:grosses AS numeric[]), CAST(:runs AS uuid[]), CAST(:sources AS text[]), "
    "CAST(:statuses AS text[]), CAST(:credits AS uuid[]), CAST(:contributions AS numeric[])) "
    "AS u (c, r, f, p, role, g, run, src, st, cr, contribution)"
)
_INSERT_REVISION_SEALS = text(
    "INSERT INTO spa.case_revision_seal (tenant_id, case_id, revision_no, flags, lines) "
    "SELECT :t, u.c, u.r, u.fl, u.li FROM unnest(CAST(:cases AS uuid[]), "
    "CAST(:revs AS integer[]), CAST(:flags AS integer[]), CAST(:lines AS integer[])) "
    "AS u (c, r, fl, li)"
)
_UPDATE_HEADS = text(
    "UPDATE spa.review_case c SET status = u.st, version = c.version + 1, revision_no = u.r, "
    "updated_at = clock_timestamp() FROM unnest(CAST(:cases AS uuid[]), "
    "CAST(:revs AS integer[]), CAST(:statuses AS text[])) AS u (id, r, st) "
    "WHERE c.tenant_id = :t AND c.id = u.id"
)
_INSERT_LINKS = text(
    "INSERT INTO spa.case_link (tenant_id, case_id, related_case_id, family, build_id, "
    "batch_no, restricted_class) SELECT :t, u.c, u.rel, u.f, :b, :n, 'STANDARD' "
    "FROM unnest(CAST(:cases AS uuid[]), CAST(:related AS uuid[]), CAST(:families AS text[])) "
    "AS u (c, rel, f)"
)
_INSERT_PROJECTIONS = text(
    "INSERT INTO spa.case_build_case (tenant_id, build_id, batch_no, case_id, revision_no, "
    "family, digest, restricted_class) SELECT :t, :b, :n, u.c, u.r, u.f, u.d, 'STANDARD' "
    "FROM unnest(CAST(:cases AS uuid[]), CAST(:revs AS integer[]), CAST(:families AS text[]), "
    "CAST(:digests AS text[])) AS u (c, r, f, d)"
)
_INSERT_SUPERSEDES = text(
    "INSERT INTO spa.case_build_supersede (tenant_id, build_id, batch_no, case_id, "
    "superseded_by) SELECT :t, :b, :n, u.c, u.by FROM unnest(CAST(:cases AS uuid[]), "
    "CAST(:by AS uuid[])) AS u (c, by)"
)
_SUPERSEDE = text(
    "UPDATE spa.review_case c SET status = 'SUPERSEDED', superseded_by = u.by, "
    "version = c.version + 1, updated_at = clock_timestamp() "
    "FROM unnest(CAST(:cases AS uuid[]), CAST(:by AS uuid[])) AS u (id, by) "
    "WHERE c.tenant_id = :t AND c.id = u.id"
)
_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, before_state, after_state) SELECT :t, 'SERVICE', 'service:cases', "
    "u.a, 'case', u.id, 'SUCCEEDED', u.before, u.after FROM unnest(CAST(:actions AS text[]), "
    "CAST(:ids AS uuid[]), CAST(:befores AS text[]), CAST(:afters AS text[])) "
    "AS u (a, id, before, after)"
)
_RECEIPT = text(
    "INSERT INTO spa.case_build_batch (tenant_id, build_id, batch_no, items_digest) "
    "VALUES (:t, :b, :n, :d)"
)
_SEAL = text(
    "INSERT INTO spa.case_build_seal (tenant_id, build_id, aggregate, components, "
    "incomplete_components, gap_targets) VALUES (:t, :b, :aggregate, :components, "
    ":incomplete, :gaps)"
)
_RECEIPTS = text("SELECT batch_no FROM spa.case_build_batch WHERE tenant_id = :t AND build_id = :b")


def case_lock_key(tenant_id: UUID) -> int:
    """Return the tenant's case lock key: exclusive for builds, shared for decisions.

    Args:
        tenant_id (UUID): The tenant.

    Returns:
        int: A signed 64-bit key for the transaction-level advisory lock functions.
    """
    digest = hashlib.sha256()
    for part in ("spa.cases", str(tenant_id)):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    return int.from_bytes(digest.digest()[:8], "big", signed=True)


def _chunks[T](items: Sequence[T]) -> Iterable[list[T]]:
    for start in range(0, len(items), CHUNK):
        yield list(items[start : start + CHUNK])


def _target(r: Any) -> TargetIdentity:
    return TargetIdentity(r.source, r.period, r.version_state, r.manifest_id, r.fp, r.run_id)


async def _targets(
    connection: AsyncConnection, tenant_id: UUID, limit: int
) -> list[TargetIdentity]:
    rows = await connection.execute(_TARGETS, {"t": tenant_id, "limit": limit})
    return [_target(r) for r in rows]


async def _atomic[T](engine: AsyncEngine, work: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    # One bounded transaction; an error once the commit has begun leaves it unknown.
    committing = False
    try:
        async with bounded(engine) as connection:
            done = await work(connection)
            committing = True  # leaving the block commits
    except (
        PlanStaleError, SourceChangedError, BuildInProgressError, BuildFencedError,
        TenantInactiveError,
    ):  # fmt: skip
        raise
    except Exception as exc:
        if committing:
            raise CommitUnknownError from exc
        raise
    return done


class PostgresCaseStore:
    """The worker's case-build reads and transactions."""

    def __init__(self, engine: AsyncEngine, max_targets: int = cp.CaseCaps().targets) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
            max_targets (int): The target limit the re-checks read up to.
        """
        self._engine = engine
        self._max_targets = max_targets

    async def targets(self, tenant_id: UUID, limit: int) -> list[TargetIdentity]:
        """Return every month of the tenant, at most ``limit + 1`` (a sentinel).

        Args:
            tenant_id (UUID): The tenant.
            limit (int): The target limit.

        Returns:
            list[TargetIdentity]: By source and period.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            return await _targets(connection, tenant_id, limit + 1)

    async def head(self, tenant_id: UUID) -> HeadBuild | None:
        """Return the newest build, if any.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            HeadBuild | None: The newest build.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            r = (await connection.execute(_HEAD, {"t": tenant_id})).first()
        if r is None:
            return None
        return HeadBuild(r.id, r.generation, r.sealed, not r.sealed and r.live, r.target_digest)

    async def runs(
        self, tenant_id: UUID, run_ids: Sequence[UUID]
    ) -> tuple[list[RunIn], list[FlagIn]]:
        """Return each pinned run's snapshot, stored reversal rows and flags.

        One short transaction per run; each run's rows are bounded by SPA-09's caps.

        Args:
            tenant_id (UUID): The tenant.
            run_ids (Sequence[UUID]): The pinned runs.

        Returns:
            tuple[list[RunIn], list[FlagIn]]: The runs and every flag.
        """
        runs: list[RunIn] = []
        flags: list[FlagIn] = []
        for run_id in run_ids:
            key = {"t": tenant_id, "r": run_id}
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                head = (await connection.execute(_RUN, key)).one()
                slots = (await connection.execute(_SLOTS, key)).all()
                reversals = (await connection.execute(_REVERSALS, key)).all()
                stored = (await connection.execute(_FLAGS, key)).all()
            runs.append(
                RunIn(
                    run_id, head.source, head.period, head.manifest_id,
                    tuple(
                        dup.Slot(s.period, dup.SlotState(s.state), s.manifest_id,
                                 s.rule_version, s.rule_fingerprint)
                        for s in slots
                    ),
                    {v.payment_id: (dup.Reversal(v.status), v.credit_payment_id)
                     for v in reversals},
                )
            )  # fmt: skip
            flags += [
                FlagIn(
                    run_id, f.pair_key, dup.Rule[f.rule], f.earlier_payment_id,
                    f.later_payment_id, f.amount, f.disposition, dup.Reversal(f.reversal_status),
                    f.credit_payment_id, f.day_gap, f.gap_boundary, f.unaligned,
                    dup.Severity(f.severity), f.reference_relation, f.expense_relation,
                )
                for f in stored
            ]  # fmt: skip
        return runs, flags

    async def payments(self, tenant_id: UUID, ids: Sequence[UUID]) -> dict[UUID, PaymentIn]:
        """Return member payments by id, in chunks.

        Args:
            tenant_id (UUID): The tenant.
            ids (Sequence[UUID]): Payment ids.

        Returns:
            dict[UUID, PaymentIn]: By id.
        """
        out: dict[UUID, PaymentIn] = {}
        for chunk in _chunks(ids):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                for p in await connection.execute(_PAYMENTS, {"t": tenant_id, "ids": chunk}):
                    row = dup.Row(
                        p.id, p.manifest_id, p.period, p.record_number, p.payment_date,
                        p.amount, p.reference, p.expense_type, _NO_SUPPLIER,
                    )  # fmt: skip
                    out[p.id] = PaymentIn(p.source, row)
        return out

    async def credit_owners(
        self, tenant_id: UUID, run_ids: Sequence[UUID], credit_ids: Sequence[UUID]
    ) -> dict[UUID, set[UUID]]:
        """Return every payment each credit is ``MATCHED`` to, across the pinned runs.

        Args:
            tenant_id (UUID): The tenant.
            run_ids (Sequence[UUID]): The pinned runs.
            credit_ids (Sequence[UUID]): The credits members use.

        Returns:
            dict[UUID, set[UUID]]: Owners by credit.
        """
        out: dict[UUID, set[UUID]] = {}
        for chunk in _chunks(credit_ids):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                params = {"t": tenant_id, "runs": list(run_ids), "ids": chunk}
                for r in await connection.execute(_OWNERS, params):
                    out.setdefault(r.credit_payment_id, set()).add(r.payment_id)
        return out

    async def open_cases(self, tenant_id: UUID, limit: int) -> list[cp.OpenCase]:
        """Return every non-terminal case with its head, at most ``limit + 1``.

        Args:
            tenant_id (UUID): The tenant.
            limit (int): The open-case limit.

        Returns:
            list[cp.OpenCase]: By id.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            result = await connection.execute(_OPEN_CASES, {"t": tenant_id, "limit": limit + 1})
            heads = result.all()
        members = await self._members(tenant_id, [(h.id, h.revision_no) for h in heads])
        linked: dict[UUID, set[UUID]] = {}
        for chunk in _chunks([h.id for h in heads]):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                for r in await connection.execute(_LINKED, {"t": tenant_id, "cases": chunk}):
                    linked.setdefault(r.case_id, set()).add(r.related_case_id)
        return [
            cp.OpenCase(
                h.id, h.case_key, Family(h.family), CaseState(h.status), h.version,
                h.revision_no, h.superseded_by, frozenset(members.get(h.id, ())),
                (h.payment_date, h.period, h.record_number, str(h.anchor)), h.digest,
                frozenset(linked.get(h.id, ())),
            )
            for h in heads
        ]  # fmt: skip

    async def _members(
        self, tenant_id: UUID, revisions: Sequence[tuple[UUID, int]]
    ) -> dict[UUID, set[UUID]]:
        out: dict[UUID, set[UUID]] = {}
        for chunk in _chunks(revisions):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                params = {"t": tenant_id, "cases": [c for c, _ in chunk],
                          "revs": [r for _, r in chunk]}  # fmt: skip
                for r in await connection.execute(_MEMBERS, params):
                    out.setdefault(r.case_id, set()).add(r.payment_id)
        return out

    async def decided(
        self, tenant_id: UUID, payment_ids: Sequence[UUID], per_payment_limit: int
    ) -> list[cp.DecidedRevision]:
        """Return the decided revisions holding any of the payments.

        Args:
            tenant_id (UUID): The tenant.
            payment_ids (Sequence[UUID]): Member payments of this build.
            per_payment_limit (int): Decided revisions allowed per payment.

        Returns:
            list[cp.DecidedRevision]: Each decided revision once.

        Raises:
            CaseCapError: ``LINEAGE_LIMIT`` beyond the per-payment limit.
        """
        hits: dict[UUID, set[tuple[UUID, int]]] = {}
        for chunk in _chunks(payment_ids):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                params = {"t": tenant_id, "ids": chunk, "cap": per_payment_limit + 1}
                for r in await connection.execute(_DECIDED, params):
                    hits.setdefault(r.payment_id, set()).add((r.case_id, r.revision_no))
        if any(len(v) > per_payment_limit for v in hits.values()):
            raise CaseCapError("LINEAGE_LIMIT")
        revisions = sorted({x for v in hits.values() for x in v}, key=lambda x: str(x[0]))
        members = await self._members(tenant_id, revisions)
        out = []
        for part in _chunks(revisions):
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                params = {"t": tenant_id, "cases": [c for c, _ in part],
                          "revs": [r for _, r in part]}  # fmt: skip
                rows = (await connection.execute(_DECIDED_CASES, params)).all()
            revs = dict(part)
            out += [
                cp.DecidedRevision(
                    r.id, r.case_key, Family(r.family), revs[r.id], r.digest,
                    frozenset(members.get(r.id, ())), r.generation,
                )
                for r in rows
            ]  # fmt: skip
        return out

    async def start(self, tenant_id: UUID, start: BuildStart) -> None:
        """Re-check the pins under the exclusive case lock and write the build and plan.

        Args:
            tenant_id (UUID): The tenant.
            start (BuildStart): The build to start.

        Raises:
            PlanStaleError: The newest generation or the open-case state changed.
            SourceChangedError: The target set changed.
            BuildInProgressError: Another build is in progress.
        """

        async def work(connection: AsyncConnection) -> None:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            await connection.execute(_LOCK, {"key": case_lock_key(tenant_id)})
            head = (await connection.execute(_HEAD, {"t": tenant_id})).first()
            if head is not None and not head.sealed and head.live:
                raise BuildInProgressError
            if (head.generation if head else 0) != start.head_generation:
                raise PlanStaleError
            targets = await _targets(connection, tenant_id, self._max_targets + 1)
            if cp.target_digest(targets) != start.target_digest:
                raise SourceChangedError
            limit = cp.CaseCaps().open_cases + 1
            state = await connection.execute(_CASE_STATE, {"t": tenant_id, "limit": limit})
            if cp.case_state_digest_rows(tuple(r) for r in state) != start.case_state_digest:
                raise PlanStaleError
            # After the lock and every plan check, before the build's first row.
            await require_statistics(connection, "cases")
            plan, totals = start.plan, start.plan.totals
            await connection.execute(
                _INSERT_BUILD,
                {
                    "t": tenant_id, "id": start.build_id, "generation": start.generation,
                    "seconds": start.publish_seconds, "target_digest": start.target_digest,
                    "case_state_digest": start.case_state_digest,
                    "plan_digest": plan.plan_digest, "targets": len(start.targets),
                    "batches": len(plan.batches), "projections": totals["projections"],
                    "new_cases": totals["new_cases"], "revisions": totals["revisions"],
                    "links": totals["links"], "supersessions": totals["supersessions"],
                },
            )  # fmt: skip
            if start.targets:
                ts = start.targets
                await connection.execute(
                    _INSERT_TARGETS,
                    {
                        "t": tenant_id, "b": start.build_id, "sources": [x.source for x in ts],
                        "periods": [x.period for x in ts],
                        "states": [x.version_state for x in ts],
                        "manifests": [x.manifest_id for x in ts],
                        "fps": [x.resolution_fingerprint for x in ts],
                        "runs": [x.run_id for x in ts],
                    },
                )  # fmt: skip
            if plan.batches:
                bs = plan.batches
                await connection.execute(
                    _INSERT_PLAN,
                    {
                        "t": tenant_id, "b": start.build_id, "nos": [b.batch_no for b in bs],
                        "kinds": [b.kind for b in bs], "items": [len(b.items) for b in bs],
                        "rows": [b.rows for b in bs], "digests": [b.items_digest for b in bs],
                    },
                )  # fmt: skip

        await _atomic(self._engine, work)

    async def _fence(self, connection: AsyncConnection, tenant_id: UUID, build_id: UUID) -> None:
        await connection.execute(_LOCK, {"key": case_lock_key(tenant_id)})
        f = (await connection.execute(_FENCE, {"t": tenant_id, "b": build_id})).one()
        if not f.newest:
            raise BuildFencedError("SUPERSEDED_BUILD")
        if not f.live:
            raise BuildFencedError("DEADLINE")
        targets = await _targets(connection, tenant_id, self._max_targets + 1)
        if cp.target_digest(targets) != f.target_digest:
            raise SourceChangedError

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        """Write one planned batch exactly, and its receipt.

        Args:
            tenant_id (UUID): The tenant.
            build_id (UUID): The build.
            batch (cp.PlannedBatch): The batch.

        Raises:
            BuildFencedError: The build may no longer write.
            SourceChangedError: The target set changed.
            PlanStaleError: A planned case isn't in its pinned state.
            CommitUnknownError: The commit outcome is unknown.
        """

        async def work(connection: AsyncConnection) -> None:
            await use_tenant(connection, tenant_id)
            await self._fence(connection, tenant_id, build_id)
            await _check_pins(connection, tenant_id, batch)
            await require_statistics(connection, "cases")  # each batch is its own commit
            if batch.kind == cp.COMPONENT:
                projections = [i for i in batch.items if isinstance(i, Projection)]
                await _write_components(connection, tenant_id, build_id, batch.batch_no,
                                        projections)  # fmt: skip
            else:
                supersessions = [i for i in batch.items if isinstance(i, Supersession)]
                await _write_supersessions(connection, tenant_id, build_id, batch.batch_no,
                                           supersessions)  # fmt: skip
            await connection.execute(
                _RECEIPT,
                {"t": tenant_id, "b": build_id, "n": batch.batch_no, "d": batch.items_digest},
            )

        await _atomic(self._engine, work)

    async def seal(
        self, tenant_id: UUID, build_id: UUID, *, aggregate: cp.Aggregate, gap_targets: int
    ) -> None:
        """Seal the build; the database proves it and writes its audit event.

        Args:
            tenant_id (UUID): The tenant.
            build_id (UUID): The build.
            aggregate (cp.Aggregate): The tenant aggregate.
            gap_targets (int): Targets without a current run.

        Raises:
            BuildFencedError: The build may no longer write.
            SourceChangedError: The target set changed.
            CommitUnknownError: The commit outcome is unknown.
        """

        async def work(connection: AsyncConnection) -> None:
            await use_tenant(connection, tenant_id)
            await self._fence(connection, tenant_id, build_id)
            await require_statistics(connection, "cases")
            await connection.execute(
                _SEAL,
                {
                    "t": tenant_id, "b": build_id, "aggregate": aggregate.exposure.amount,
                    "components": aggregate.components,
                    "incomplete": aggregate.incomplete_components, "gaps": gap_targets,
                },
            )  # fmt: skip

        await _atomic(self._engine, work)

    async def receipted_batches(self, tenant_id: UUID, build_id: UUID) -> set[int]:
        """Return the batch numbers with a committed receipt.

        Args:
            tenant_id (UUID): The tenant.
            build_id (UUID): The build.

        Returns:
            set[int]: Receipted batch numbers.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            rows = await connection.execute(_RECEIPTS, {"t": tenant_id, "b": build_id})
            return {r.batch_no for r in rows}


async def _check_pins(connection: AsyncConnection, tenant_id: UUID, batch: cp.PlannedBatch) -> None:
    expected: dict[UUID, tuple[str, int | None, int | None]] = {}
    for item in batch.items:
        if isinstance(item, Projection) and item.pinned is not None:
            pinned_status, pinned_version, pinned_revision = item.pinned
            expected[item.case_id] = (pinned_status.value, pinned_version, pinned_revision)
        elif isinstance(item, Supersession):
            expected[item.case_id] = (item.before.value, None, None)
    if not expected:
        return
    ids = sorted(expected, key=str)
    rows = await connection.execute(_LOCK_CASES, {"t": tenant_id, "ids": ids})
    found = {r.id: r for r in rows}
    for case_id, (want, want_version, want_revision) in expected.items():
        r = found.get(case_id)
        if r is None or r.status != want:
            raise PlanStaleError
        if want_version is not None and (r.version, r.revision_no) != (want_version, want_revision):
            raise PlanStaleError


async def _write_components(
    connection: AsyncConnection,
    tenant_id: UUID,
    build_id: UUID,
    batch_no: int,
    projections: Sequence[Projection],
) -> None:
    new = [(p, p.content, p.after) for p in projections if p.new_case_key is not None]
    revised = [p for p in projections if p.content is not None]
    key = {"t": tenant_id, "b": build_id}
    if new:
        await connection.execute(
            _INSERT_CASES,
            {
                **key, "ids": [p.case_id for p, _, _ in new],
                "keys": [p.new_case_key for p, _, _ in new],
                "families": [_family(c) for _, c, _ in new],
                "statuses": [_status(a) for _, _, a in new],
                "origins": [p.origin_case_id for p, _, _ in new],
            },
        )  # fmt: skip
    if revised:
        contents = [(p, p.content) for p in revised if p.content is not None]
        await connection.execute(
            _INSERT_REVISIONS,
            {
                **key, "cases": [p.case_id for p, _ in contents],
                "revs": [p.revision_no for p, _ in contents],
                "families": [c.family.value for _, c in contents],
                "anchors": [c.anchor for _, c in contents],
                "keys": [c.grouping_key for _, c in contents],
                "amounts": [c.amount.amount for _, c in contents],
                "ns": [c.n for _, c in contents], "ms": [c.m for _, c in contents],
                "cfs": [c.candidate_flags for _, c in contents],
                "sfs": [c.suppressed_flags for _, c in contents],
                "severities": [c.severity.value for _, c in contents],
                "reasons": [",".join(sorted(r.value for r in c.reasons)) for _, c in contents],
                "exposures": [c.exposure.amount for _, c in contents],
                "digests": [c.digest for _, c in contents],
            },
        )  # fmt: skip
        flags = [(p, c, f) for p, c in contents for f in c.flags]
        await connection.execute(
            _INSERT_FLAGS,
            {
                **key, "cases": [p.case_id for p, _, _ in flags],
                "revs": [p.revision_no for p, _, _ in flags],
                "families": [c.family.value for _, c, _ in flags],
                "runs": [f.run_id for _, _, f in flags], "keys": [f.pair_key for _, _, f in flags],
                "rules": [f.rule.name for _, _, f in flags],
                "earlier": [f.earlier for _, _, f in flags],
                "later": [f.later for _, _, f in flags],
                "dispositions": [f.disposition for _, _, f in flags],
                "statuses": [f.reversal_status.value for _, _, f in flags],
                "credits": [f.credit for _, _, f in flags],
                "severities": [f.severity.value for _, _, f in flags],
            },
        )  # fmt: skip
        lines = [(p, c, ln) for p, c in contents for ln in c.lines]
        await connection.execute(
            _INSERT_LINES,
            {
                **key, "cases": [p.case_id for p, _, _ in lines],
                "revs": [p.revision_no for p, _, _ in lines],
                "families": [c.family.value for _, c, _ in lines],
                "payments": [ln.payment_id for _, _, ln in lines],
                "roles": [ln.role.value for _, _, ln in lines],
                "grosses": [ln.gross.amount for _, _, ln in lines],
                "runs": [ln.status.target_run_id for _, _, ln in lines],
                "sources": [ln.status.source.value for _, _, ln in lines],
                "statuses": [ln.status.status.value for _, _, ln in lines],
                "credits": [ln.status.credit for _, _, ln in lines],
                "contributions": [ln.contribution.amount for _, _, ln in lines],
            },
        )  # fmt: skip
        await connection.execute(
            _INSERT_REVISION_SEALS,
            {
                **key, "cases": [p.case_id for p, _ in contents],
                "revs": [p.revision_no for p, _ in contents],
                "flags": [len(c.flags) for _, c in contents],
                "lines": [len(c.lines) for _, c in contents],
            },
        )  # fmt: skip
        heads = [p for p in revised if p.new_case_key is None]
        if heads:
            await connection.execute(
                _UPDATE_HEADS,
                {
                    **key, "cases": [p.case_id for p in heads],
                    "revs": [p.revision_no for p in heads],
                    "statuses": [_status(p.after) for p in heads],
                },
            )  # fmt: skip
    links = [(p, rel) for p in projections for rel in p.links]
    if links:
        families = await _families(connection, tenant_id, [p.case_id for p, _ in links])
        await connection.execute(
            _INSERT_LINKS,
            {
                **key, "n": batch_no, "cases": [p.case_id for p, _ in links],
                "related": [rel for _, rel in links],
                "families": [families[p.case_id] for p, _ in links],
            },
        )  # fmt: skip
    families = await _families(connection, tenant_id, [p.case_id for p in projections])
    await connection.execute(
        _INSERT_PROJECTIONS,
        {
            **key, "n": batch_no, "cases": [p.case_id for p in projections],
            "revs": [p.revision_no for p in projections],
            "families": [families[p.case_id] for p in projections],
            "digests": [p.digest for p in projections],
        },
    )  # fmt: skip
    audits: list[tuple[str, UUID, CaseState | None, CaseState | None]] = []
    for p in projections:
        if p.new_case_key is not None:
            audits.append(("case.created", p.case_id, None, p.after))
        elif p.content is not None:
            action = "case.reopened" if p.before is CaseState.SUPERSEDED else "case.revised"
            audits.append((action, p.case_id, p.before, p.after))
    await _audit(connection, tenant_id, audits)


def _family(content: object) -> str:
    # New cases and new revisions always carry content (the plan's invariant).
    assert isinstance(content, RevisionContent)  # noqa: S101
    return content.family.value


def _status(status: CaseState | None) -> str:
    # A new case or a new revision always names its status after (the plan's invariant).
    assert status is not None  # noqa: S101
    return status.value


_FAMILIES = text(
    "SELECT id, family FROM spa.review_case WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[]))"
)


async def _families(
    connection: AsyncConnection, tenant_id: UUID, ids: Sequence[UUID]
) -> dict[UUID, str]:
    rows = await connection.execute(_FAMILIES, {"t": tenant_id, "ids": list(set(ids))})
    return {r.id: r.family for r in rows}


async def _write_supersessions(
    connection: AsyncConnection,
    tenant_id: UUID,
    build_id: UUID,
    batch_no: int,
    items: Sequence[Supersession],
) -> None:
    params = {
        "t": tenant_id, "b": build_id, "n": batch_no, "cases": [s.case_id for s in items],
        "by": [s.superseded_by for s in items],
    }  # fmt: skip
    await connection.execute(_INSERT_SUPERSEDES, params)
    await connection.execute(_SUPERSEDE, params)
    await _audit(
        connection,
        tenant_id,
        [("case.superseded", s.case_id, s.before, CaseState.SUPERSEDED) for s in items],
    )


async def _audit(
    connection: AsyncConnection,
    tenant_id: UUID,
    events: Sequence[tuple[str, UUID, CaseState | None, CaseState | None]],
) -> None:
    if not events:
        return
    await connection.execute(
        _AUDIT,
        {
            "t": tenant_id, "actions": [a for a, _, _, _ in events],
            "ids": [i for _, i, _, _ in events],
            "befores": [b.value if b else None for _, _, b, _ in events],
            "afters": [a.value if a else None for _, _, _, a in events],
        },
    )  # fmt: skip


# --- The API role's case reads and decisions (spa_app, member context) ---------------------

_RANK = "CASE v.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END"
# The current build holds this case at its head revision (``e`` is the evidence state);
# the agent's head check uses the same rule.
CURRENT_RULE = (
    "EXISTS (SELECT 1 FROM spa.case_build_case p WHERE p.tenant_id = c.tenant_id "
    "AND p.build_id = (SELECT build_id FROM e) AND p.case_id = c.id "
    "AND p.revision_no = c.revision_no)"
)
# The head revision's member payments, through the evidence view (tenant-scoped by RLS).
_HEAD_PAYMENTS = (
    "FROM spa.case_evidence_payment x WHERE x.tenant_id = c.tenant_id AND x.case_id = c.id "
    "AND x.revision_no = c.revision_no"
)
# Many payments' provenance classes as one (migration 0012's rule; a unit test keeps them
# equal): unknown wins, then all one class, else published and synthetic together.
PROVENANCE_COMBINE = (
    "CASE WHEN count(*) = 0 OR bool_or(provenance = 'UNKNOWN') THEN 'UNKNOWN' "
    "WHEN bool_and(provenance = 'SYNTHETIC') THEN 'SYNTHETIC' "
    "WHEN bool_and(provenance = 'PUBLISHED') THEN 'PUBLISHED' ELSE 'MIXED' END"
)
_CASE_COLUMNS = (
    "c.id, c.family, c.status, v.severity, v.amount, v.n, v.exposure, v.reasons, c.version, "
    f"c.revision_no, {CURRENT_RULE} AS current, "
    f"ARRAY(SELECT DISTINCT x.source {_HEAD_PAYMENTS} ORDER BY 1) AS sources, "
    f"ARRAY(SELECT DISTINCT x.supplier_name {_HEAD_PAYMENTS} "
    " AND x.supplier_name IS NOT NULL ORDER BY 1 LIMIT 3) AS suppliers, "
    f"(SELECT {PROVENANCE_COMBINE} FROM spa.case_provenance(c.id, c.revision_no)) AS provenance"
)
_HEAD_JOIN = (
    "FROM spa.review_case c JOIN spa.case_revision v ON v.tenant_id = c.tenant_id "
    "AND v.case_id = c.id AND v.revision_no = c.revision_no"
)
_EVIDENCE = "WITH e AS (SELECT generation, build_id, state FROM spa.case_evidence_state()) "
_LIST = text(
    # The window count runs before LIMIT and OFFSET: every case matching the filters.
    _EVIDENCE + f"SELECT {_CASE_COLUMNS}, (SELECT generation FROM e) AS generation, "
    f"count(*) OVER () AS total {_HEAD_JOIN} "
    "WHERE c.status = ANY(CAST(:statuses AS text[])) "
    "AND (CAST(:family AS text) IS NULL OR c.family = CAST(:family AS text)) "
    "AND (CAST(:severity AS text) IS NULL OR v.severity = CAST(:severity AS text)) "
    "AND (CAST(:supplier AS text) IS NULL OR c.id::text LIKE CAST(:id_start AS text) "
    f" OR EXISTS (SELECT 1 {_HEAD_PAYMENTS} AND x.supplier_name ILIKE CAST(:supplier AS text) "
    "  ESCAPE '\\')) "
    f"AND (CAST(:source AS text) IS NULL OR EXISTS (SELECT 1 {_HEAD_PAYMENTS} "
    " AND x.source = CAST(:source AS text))) "
    f"AND (CAST(:rank AS integer) IS NULL OR ({_RANK}, -v.exposure, c.id) > "
    "(CAST(:rank AS integer), -CAST(:exposure AS numeric), CAST(:after AS uuid))) "
    f"ORDER BY {_RANK}, v.exposure DESC, c.id LIMIT :limit OFFSET :offset"
)
_SUMMARY = text(
    _EVIDENCE + "SELECT e.state, s.aggregate, s.incomplete_components, "
    "(SELECT count(*) FROM spa.case_build_target t WHERE t.build_id = e.build_id) AS targets, "
    "(SELECT count(*) FROM spa.case_build_target t WHERE t.build_id = e.build_id "
    " AND t.run_id IS NULL) AS gaps, "
    "ARRAY(SELECT DISTINCT t.source FROM spa.case_build_target t "
    " WHERE t.build_id = e.build_id ORDER BY 1) AS sources, "
    "(SELECT coalesce(json_object_agg(x.status, x.n), '{}') FROM (SELECT c.status, "
    " count(*) AS n FROM spa.case_build_case p JOIN spa.review_case c "
    " ON c.tenant_id = p.tenant_id AND c.id = p.case_id WHERE p.build_id = e.build_id "
    " GROUP BY c.status) x) AS counts, "
    # The same cases' potential exposure, by live status, at each case's current revision.
    "(SELECT coalesce(json_object_agg(x.status, x.total), '{}') FROM (SELECT c.status, "
    " sum(v.exposure)::text AS total FROM spa.case_build_case p JOIN spa.review_case c "
    " ON c.tenant_id = p.tenant_id AND c.id = p.case_id JOIN spa.case_revision v "
    " ON v.tenant_id = c.tenant_id AND v.case_id = c.id AND v.revision_no = c.revision_no "
    " WHERE p.build_id = e.build_id GROUP BY c.status) x) AS exposures, "
    "last.aggregate AS last_aggregate, last.gap_targets AS last_gaps, "
    "last.incomplete_components AS last_incomplete, last.targets AS last_targets, "
    "last.sealed_at AS last_sealed_at, spa.evidence_provenance() AS provenance "
    "FROM e LEFT JOIN spa.case_build_seal s ON s.build_id = e.build_id "
    "LEFT JOIN LATERAL (SELECT s2.aggregate, s2.gap_targets, s2.incomplete_components, "
    " s2.sealed_at, b.targets "
    " FROM spa.case_build_seal s2 JOIN spa.case_build b ON b.tenant_id = s2.tenant_id "
    " AND b.id = s2.build_id ORDER BY b.generation DESC LIMIT 1) last ON true"
)
_DETAIL = text(
    _EVIDENCE + f"SELECT {_CASE_COLUMNS}, v.anchor_payment_id, c.superseded_by, c.origin_case_id, "
    "(SELECT coalesce(json_agg(d ORDER BY d.decided_at DESC, d.id), '[]') FROM ("
    " SELECT id, decision, final, case_version, revision_no, actor_role, decided_at "
    " FROM spa.review_decision WHERE tenant_id = c.tenant_id AND case_id = c.id "
    " ORDER BY decided_at DESC, id LIMIT 20) d) AS decisions, "
    "(SELECT count(*) FROM spa.review_decision WHERE tenant_id = c.tenant_id "
    " AND case_id = c.id) AS decisions_total, "
    "(SELECT coalesce(json_agg(l.related_case_id ORDER BY l.related_case_id), '[]') FROM ("
    " SELECT related_case_id FROM spa.case_link WHERE tenant_id = c.tenant_id "
    " AND case_id = c.id ORDER BY related_case_id LIMIT 20) l) AS links, "
    "(SELECT count(*) FROM spa.case_link WHERE tenant_id = c.tenant_id "
    " AND case_id = c.id) AS links_total "
    f"{_HEAD_JOIN} WHERE c.id = :c"
)
# The original first, then copies by payment date, source and record (fixed-width, so the
# text sorts as the tuple would); the payment ID makes it unique. The service checks it.
_MEMBER_KEY = (
    "(CASE p.role WHEN 'ORIGINAL' THEN '0' ELSE '1' END) || "
    "to_char(x.payment_date, 'YYYYMMDD') || rpad(x.source, 32) || "
    "lpad(x.record_number::text, 6, '0') || p.payment_id::text"
)
# A member payment's company (SPA-15): its exact spelling's supplier, that supplier's
# current link if it is a LINK, and the found profile the link rests on. Each step is a
# keyed probe (LATERAL ... LIMIT 1), as in spa.payment_supplier.
_MEMBER_COMPANY_COLUMNS = (
    "co.company_number, co.company_name, co.company_status, co.company_incorporated_on, "
    "co.company_dissolved_on, co.company_checked_at, co.company_link"
)
_MEMBER_COMPANY = (
    "LEFT JOIN LATERAL (SELECT k.company_number, k.company_name, "
    "k.raw_status AS company_status, k.incorporated_on AS company_incorporated_on, "
    "k.dissolved_on AS company_dissolved_on, k.checked_at AS company_checked_at, "
    "l.method AS company_link "
    "FROM spa.supplier_alias a "
    "JOIN spa.supplier s ON s.tenant_id = a.tenant_id "
    "AND s.origin_rule_version = a.rule_version AND s.origin_key = a.name_key "
    "JOIN LATERAL (SELECT v.action, v.method, v.profile_check_id FROM spa.supplier_company v "
    "WHERE v.tenant_id = s.tenant_id AND v.supplier_id = s.id "
    "ORDER BY v.version DESC LIMIT 1) l ON l.action = 'LINK' "
    "JOIN spa.company_check k ON k.tenant_id = s.tenant_id AND k.id = l.profile_check_id "
    "WHERE a.tenant_id = x.tenant_id AND a.rule_version = 'name-norm/1' "
    'AND a.exact_name = x.supplier_name COLLATE "C" LIMIT 1) co ON true'
)
_EXISTS = text("SELECT revision_no FROM spa.review_case WHERE id = :c")
_PAGES = {
    "members": text(
        f"SELECT {_MEMBER_KEY} AS key, p.payment_id, p.role, p.gross, p.reversal_status, "
        "p.reversal_source, p.credit_payment_id, x.payment_date, x.period, x.record_number, "
        "x.supplier_name, x.source, coalesce(pv.provenance, 'UNKNOWN') AS provenance, "
        f"{_MEMBER_COMPANY_COLUMNS} "
        "FROM spa.case_payment p JOIN spa.case_evidence_payment x "
        "ON x.tenant_id = p.tenant_id AND x.case_id = p.case_id "
        "AND x.revision_no = p.revision_no AND x.payment_id = p.payment_id "
        "LEFT JOIN spa.case_provenance(:c, :r) pv ON pv.payment_id = p.payment_id "
        f"{_MEMBER_COMPANY} "
        "WHERE p.case_id = :c AND p.revision_no = :r "
        f'AND (CAST(:after AS text) IS NULL OR ({_MEMBER_KEY}) COLLATE "C" > :after) '
        f'ORDER BY ({_MEMBER_KEY}) COLLATE "C" LIMIT :limit'
    ),
    "flags": text(
        "SELECT f.pair_key AS key, f.pair_key, f.rule, f.disposition, f.earlier_payment_id, "
        "f.later_payment_id, f.reversal_status, f.credit_payment_id, f.severity "
        "FROM spa.case_flag f WHERE f.case_id = :c AND f.revision_no = :r "
        'AND (CAST(:after AS text) IS NULL OR f.pair_key COLLATE "C" > :after) '
        'ORDER BY f.pair_key COLLATE "C" LIMIT :limit'
    ),
    "decisions": text(
        "SELECT d.id::text AS key, d.id, d.decision, d.final, d.case_version, d.revision_no, "
        "d.actor_role, d.decided_at FROM spa.review_decision d WHERE d.case_id = :c "
        "AND CAST(:r AS integer) IS NOT NULL "
        'AND (CAST(:after AS text) IS NULL OR d.id::text COLLATE "C" > :after) '
        'ORDER BY d.id::text COLLATE "C" LIMIT :limit'
    ),
    "links": text(
        "SELECT l.related_case_id::text AS key, l.related_case_id FROM spa.case_link l "
        "WHERE l.case_id = :c AND CAST(:r AS integer) IS NOT NULL "
        'AND (CAST(:after AS text) IS NULL OR l.related_case_id::text COLLATE "C" > :after) '
        'ORDER BY l.related_case_id::text COLLATE "C" LIMIT :limit'
    ),
}
_LOCK_SHARED = text("SELECT pg_advisory_xact_lock_shared(:key)")
# The decision path's by-id statements also name the context's tenant: row-level security
# is the boundary, and an id is never trusted as one on its own.
_LOCK_CASE = text(
    "SELECT id, status, version, revision_no FROM spa.review_case "
    f"WHERE id = :c AND tenant_id = {CURRENT_TENANT} FOR UPDATE"
)
_SHARE_CASE = text(
    f"SELECT id FROM spa.review_case WHERE id = :c AND tenant_id = {CURRENT_TENANT} FOR SHARE"
)
_NOW = text("SELECT clock_timestamp()")
_DECISION = text(
    "SELECT decision, final FROM spa.review_decision "
    f"WHERE id = :d AND tenant_id = {CURRENT_TENANT}"
)
_FIND = text(
    "SELECT id, case_id, request_digest FROM spa.review_decision "
    "WHERE actor_directory = :tid AND actor_oid = :oid AND idempotency_key = :key "
    f"AND tenant_id = {CURRENT_TENANT}"
)
_CURRENT_BUILD = text(
    "SELECT e.build_id FROM spa.case_evidence_state() e WHERE e.build_id IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM spa.case_build_case p WHERE p.build_id = e.build_id "
    "AND p.case_id = :c AND p.revision_no = :r)"
)
_INSERT_DECISION = text(
    "INSERT INTO spa.review_decision (tenant_id, id, case_id, case_version, revision_no, "
    "build_id, decision, actor_directory, actor_oid, actor_pseudonym, actor_role, label_source, "
    "label_kind, rule_fingerprint, idempotency_key, request_digest, restricted_class) VALUES "
    "(:t, :id, :c, :v, :r, :b, :d, :tid, :oid, :ps, 'assurance_analyst', 'HUMAN_REVIEW', "
    "'WORKFLOW_DISPOSITION', :fp, :key, :digest, 'STANDARD') "
    "ON CONFLICT (tenant_id, actor_directory, actor_oid, idempotency_key) DO NOTHING "
    "RETURNING id"
)
_TRANSITION = text(
    "UPDATE spa.review_case SET status = :s, version = version + 1, last_decision_id = :d, "
    "updated_at = clock_timestamp() WHERE id = :c AND version = :v "
    f"AND tenant_id = {CURRENT_TENANT}"
)
_HUMAN_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, reason, before_state, after_state) VALUES (:t, 'HUMAN', :ps, :a, "
    "'case', :c, :outcome, :reason, :before, :after)"
)


def _summary(r: Any) -> CaseSummary:
    sources = tuple(SourceRef(code, source_name(code)) for code in r.sources)
    return CaseSummary(
        r.id, r.family, r.status, r.severity, f"{r.amount:f}", r.n, f"{r.exposure:f}",
        bool(r.current), tuple(r.reasons), r.version, r.revision_no, sources,
        tuple(r.suppliers), r.provenance,
    )  # fmt: skip


_RETRY_STATES: Final = frozenset({"55P03", "57014", "40P01", "40001"})
"""Lock wait, statement timeout, deadlock, serialization: safe to retry the same request."""
_NOT_CURRENT: Final = "decision must cite the case as it stands on current evidence"


async def lock_case_shared(connection: AsyncConnection, tenant_id: UUID, case_id: UUID) -> bool:
    """Take the tenant's shared case lock, then the case row ``FOR SHARE``.

    The sibling of :meth:`PostgresCaseTransaction.lock_case` for readers that must hold
    the case still: a build (exclusive advisory lock) and a decision (row ``FOR UPDATE``)
    both wait.

    Args:
        connection (AsyncConnection): The caller's transaction, in the tenant's context.
        tenant_id (UUID): The tenant.
        case_id (UUID): The case.

    Returns:
        bool: Whether the case is visible (and now locked).
    """
    await connection.execute(_LOCK_SHARED, {"key": case_lock_key(tenant_id)})
    return (await connection.execute(_SHARE_CASE, {"c": case_id})).first() is not None


class PostgresCaseTransaction:
    """Case reads and decisions on the API role's authorized connection."""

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

    async def summary(self) -> TenantSummary:
        """Return the tenant summary in one statement.

        Returns:
            TenantSummary: State, coverage, aggregate and live counts.
        """
        from spa.db.anomaly_cases import post_dissolution

        r = (await self._connection.execute(_SUMMARY)).one()
        second = await post_dissolution(self._connection)
        counts = {str(k): int(v) for k, v in _json(r.counts).items()} if r.counts else {}
        if r.state != "CURRENT":
            historical = None
            if r.last_sealed_at is not None:
                coverage, shown = _coverage(
                    int(r.last_targets), int(r.last_gaps), int(r.last_incomplete),
                    r.last_aggregate,
                )  # fmt: skip
                historical = {"coverage": coverage, "gap_targets": str(r.last_gaps),
                              "sealed_at": r.last_sealed_at.isoformat()}  # fmt: skip
                if shown is not None:
                    historical["aggregate"] = shown
            return TenantSummary(
                r.state, None, None, {}, 0, 0, historical, (), r.provenance,
                post_dissolution=second,
            )  # fmt: skip
        coverage, shown = _coverage(
            int(r.targets), int(r.gaps), int(r.incomplete_components), r.aggregate
        )
        covered = int(r.targets) - int(r.gaps)
        sources = tuple(SourceRef(code, source_name(code)) for code in r.sources)
        # Split only a figure that is shown: never a partial total presented as complete.
        split = {str(k): str(v) for k, v in _json(r.exposures).items()} if shown else {}
        return TenantSummary(
            r.state,
            coverage,
            shown,
            counts,
            covered,
            int(r.gaps),
            None,
            sources,
            r.provenance,
            split,
            second,
        )

    async def list_cases(
        self,
        status: Sequence[str],
        family: str | None,
        severity: str | None,
        limit: int,
        after: tuple[int, str, str] | None,
        search: CaseSearch | None = None,
        offset: int = 0,
    ) -> tuple[list[CaseSummary], int | None, int | None]:
        """Return a page of cases, the generation and the matching total, in one statement.

        Args:
            status (Sequence[str]): Statuses.
            family (str | None): A family filter.
            severity (str | None): A severity filter.
            limit (int): Rows to read.
            after (tuple[int, str, str] | None): The keyset position.
            search (CaseSearch | None): Checked search text and source filter.
            offset (int): Matching cases to skip (offset paging; 0 with a cursor).

        Returns:
            tuple[list[CaseSummary], int | None, int | None]: The rows, the generation, and
            how many cases match (past the cursor, with one); None when the page is empty
            past the start, where the window count has no row to ride on.
        """
        rank, exposure, last = after if after else (None, None, None)
        rows = (
            await self._connection.execute(
                _LIST,
                {
                    "statuses": list(status),
                    "family": family,
                    "severity": severity,
                    "rank": rank,
                    "exposure": exposure,
                    "after": last,
                    "limit": limit,
                    "offset": offset,
                    "supplier": search.supplier if search else None,
                    "id_start": search.id_start if search else None,
                    "source": search.source if search else None,
                },
            )
        ).all()
        generation = rows[0].generation if rows else None
        total = int(rows[0].total) if rows else (0 if offset == 0 else None)
        return [_summary(r) for r in rows], generation, total

    async def detail(self, case_id: UUID) -> CaseDetail | None:
        """Return one case with its bounded history, in one statement.

        Args:
            case_id (UUID): The case.

        Returns:
            CaseDetail | None: None if not visible.
        """
        from spa.app.cases import DecisionView

        r = (await self._connection.execute(_DETAIL, {"c": case_id})).first()
        if r is None:
            return None
        decisions = tuple(
            DecisionView(
                UUID(d["id"]), d["decision"], d["final"], d["case_version"], d["revision_no"],
                d["actor_role"], d["decided_at"],
            )
            for d in _json(r.decisions)
        )  # fmt: skip
        links = tuple(UUID(x) for x in _json(r.links))
        return CaseDetail(
            _summary(r), r.anchor_payment_id, r.superseded_by, r.origin_case_id, decisions,
            int(r.decisions_total), links, int(r.links_total),
        )  # fmt: skip

    async def page(
        self, kind: str, case_id: UUID, limit: int, after: str | None
    ) -> list[dict[str, object]] | None:
        """Return a page of a case's head members or flags, or its decisions or links.

        Args:
            kind (str): ``members``, ``flags``, ``decisions`` or ``links``.
            case_id (UUID): The case.
            limit (int): Rows to read.
            after (str | None): The keyset position.

        Returns:
            list[dict[str, object]] | None: Rows with a ``key``; None if no such case.
        """
        head = (await self._connection.execute(_EXISTS, {"c": case_id})).first()
        if head is None:
            return None
        rows = await self._connection.execute(
            _PAGES[kind], {"c": case_id, "r": head.revision_no, "after": after, "limit": limit}
        )
        return [{k: _plain(v) for k, v in row._mapping.items()} for row in rows]

    async def lock_case(self, tenant_id: UUID, case_id: UUID) -> LockedCase | None:
        """Take the tenant's shared case lock, then the case row ``FOR UPDATE``.

        Args:
            tenant_id (UUID): The tenant.
            case_id (UUID): The case.

        Returns:
            LockedCase | None: None if not visible.
        """
        await self._run(_LOCK_SHARED, {"key": case_lock_key(tenant_id)})
        r = (await self._run(_LOCK_CASE, {"c": case_id})).first()
        return None if r is None else LockedCase(r.id, r.status, r.version, r.revision_no)

    async def decision(self, decision_id: UUID) -> tuple[str, bool] | None:
        """Return a decision's code and finality.

        Args:
            decision_id (UUID): The decision.

        Returns:
            tuple[str, bool] | None: Code and finality, or None if not visible.
        """
        r = (await self._run(_DECISION, {"d": decision_id})).first()
        return None if r is None else (r.decision, bool(r.final))

    async def now(self) -> Any:
        """Return the database clock now.

        Returns:
            datetime: ``clock_timestamp()``.
        """
        return (await self._connection.execute(_NOW)).scalar_one()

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

    async def current_build(self, case_id: UUID, revision_no: int) -> UUID | None:
        """Return the current build if it holds this revision of the case.

        Args:
            case_id (UUID): The case.
            revision_no (int): Its head revision.

        Returns:
            UUID | None: The build, or None when no current build holds it.
        """
        r = await self._run(_CURRENT_BUILD, {"c": case_id, "r": revision_no})
        value = r.scalar()
        return value if isinstance(value, UUID) else None

    async def insert_decision(self, row: dict[str, object]) -> None:
        """Insert the decision.

        Args:
            row (dict[str, object]): Its values.

        Raises:
            DuplicateKeyError: Another request committed the same key first.
        """
        from spa.app.cases import DuplicateKeyError

        if (await self._run(_INSERT_DECISION, row)).first() is None:
            raise DuplicateKeyError

    async def transition(
        self, case_id: UUID, status: str, decision_id: UUID, expected_version: int
    ) -> int:
        """Move the case by exactly one version to the decision's status.

        Args:
            case_id (UUID): The case.
            status (str): Its new status.
            decision_id (UUID): The decision that moves it.
            expected_version (int): The locked version.

        Returns:
            int: Rows changed (1, or 0 if it had moved).
        """
        result = await self._run(
            _TRANSITION, {"c": case_id, "s": status, "d": decision_id, "v": expected_version}
        )
        return int(result.rowcount)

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
            case_id (UUID): The case.
            reason (str): A lower-case code.
            before (str): The status before.
            after (str): The status after.
            outcome (str): ``SUCCEEDED`` or ``REFUSED``.
        """
        await self._run(
            _HUMAN_AUDIT,
            {"t": tenant_id, "ps": pseudonym, "a": action, "c": case_id, "outcome": outcome,
             "reason": reason, "before": before, "after": after},
        )  # fmt: skip


def _coverage(
    targets: int, gaps: int, incomplete: int, aggregate: Decimal
) -> tuple[str, str | None]:
    # Missing months are never shown as a zero: a figure only when complete, or partial
    # and above zero (it can only grow once the gaps close).
    if targets == 0:
        return "NO_TARGETS", None
    if gaps > 0 or incomplete > 0:
        return "PARTIAL", (f"{aggregate:f}" if aggregate > 0 else None)
    return "COMPLETE", f"{aggregate:f}"


def _json(value: Any) -> Any:
    # The driver may decode json itself; accept either form.
    import json

    return json.loads(value) if isinstance(value, str | bytes) else value


def _plain(value: object) -> object:
    # JSON-safe values for page rows: ids and dates as text, money as exact strings.
    from datetime import date, datetime
    from decimal import Decimal

    if isinstance(value, UUID | date | datetime):
        return value.isoformat() if not isinstance(value, UUID) else str(value)
    if isinstance(value, Decimal):
        return f"{value:f}"
    return value
