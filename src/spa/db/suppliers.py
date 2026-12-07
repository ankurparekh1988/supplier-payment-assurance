"""PostgreSQL store for supplier resolution, as the worker.

Short transactions (2 s per statement and lock wait, 10 s overall), each under the
tenant's service context with the tenant's status checked first. No lock is taken on
``source_manifest``: a version's verification is final, so it is read plainly, and
provenance points at the immutable payment. Inserts run in one fixed order (keys,
suppliers, aliases), each sorted by its key in C collation inside the statement, so
concurrent writers queue on unique keys in the same order; a deadlock is still possible
and fails the chunk, with nothing retried here. After writing, the chunk re-reads what
it needed and stops on any disagreement rather than trusting ``ON CONFLICT``.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final, TypeVar
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.ingest import CommitUnknownError, TenantInactiveError
from spa.app.suppliers import (
    Completion,
    Counts,
    Named,
    RuleMismatchError,
    Spelling,
    VersionNames,
    VersionNotFoundError,
    VersionNotVerifiedError,
    Written,
)
from spa.db.outbox import bounded
from spa.db.source_scope import require_active, use_tenant
from spa.db.statistics import require_statistics

RESOLVE_ACTOR: Final = "service:resolve"

_VERSION = text(
    "SELECT status, raw_disposition FROM spa.source_manifest WHERE tenant_id = :t AND id = :id"
)
_DONE = text(
    "SELECT rule_fingerprint, named_payments, absent_payments, distinct_spellings, "
    "resolved_spellings, excluded_spellings, exact_only_spellings, resolved_payments, "
    "excluded_payments "
    "FROM spa.supplier_resolution WHERE tenant_id = :t AND manifest_id = :id "
    "AND rule_version = :rule"
)
_NAMES = text(
    'SELECT supplier_name COLLATE "C" AS name, min(record_number) AS first_record, '
    "count(*) AS payments FROM spa.payment "
    "WHERE tenant_id = :t AND manifest_id = :id AND supplier_status = 'NAMED' "
    "GROUP BY 1 ORDER BY name"
)
_ABSENT = text(
    "SELECT count(*) FROM spa.payment "
    "WHERE tenant_id = :t AND manifest_id = :id AND supplier_status <> 'NAMED'"
)
_INSERT_KEYS = text(
    "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key, exclusion) "
    "SELECT :t, :rule, u.k, u.x FROM unnest(CAST(:keys AS text[]), "
    'CAST(:exclusions AS text[])) AS u (k, x) ORDER BY u.k COLLATE "C" '
    "ON CONFLICT (tenant_id, rule_version, name_key) DO NOTHING RETURNING name_key, exclusion"
)
_INSERT_SUPPLIERS = text(
    "INSERT INTO spa.supplier (tenant_id, id, origin_rule_version, origin_key) "
    "SELECT :t, u.s, :rule, u.k FROM unnest(CAST(:ids AS uuid[]), CAST(:keys AS text[])) "
    'AS u (s, k) ORDER BY u.k COLLATE "C"'
)
# Two lookups on leading key columns rather than a join, so no plan rescans one table per
# row of the other (a join did, under stale statistics).
_READ_KEYS = text(
    "SELECT name_key, exclusion FROM spa.supplier_key "
    "WHERE tenant_id = :t AND rule_version = :rule AND name_key = ANY(CAST(:keys AS text[]))"
)
_READ_SUPPLIERS = text(
    "SELECT origin_key, id FROM spa.supplier WHERE tenant_id = :t "
    "AND origin_rule_version = :rule AND origin_key = ANY(CAST(:keys AS text[]))"
)
_INSERT_ALIASES = text(
    "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, method, "
    "mode, exclusion, first_manifest_id, first_record_number) "
    "SELECT :t, :rule, u.n, u.k, u.method, u.mode, u.x, :id, u.r "
    "FROM unnest(CAST(:names AS text[]), CAST(:keys AS text[]), CAST(:methods AS text[]), "
    "CAST(:modes AS text[]), CAST(:exclusions AS text[]), CAST(:records AS integer[])) "
    'AS u (n, k, method, mode, x, r) ORDER BY u.n COLLATE "C" '
    "ON CONFLICT (exact_name, tenant_id, rule_version) DO NOTHING"
)
_READ_ALIASES = text(
    "SELECT exact_name, name_key, mode, exclusion FROM spa.supplier_alias "
    "WHERE tenant_id = :t AND rule_version = :rule AND exact_name = ANY(CAST(:names AS text[]))"
)
_COMPLETE = text(
    "INSERT INTO spa.supplier_resolution (tenant_id, manifest_id, rule_version, "
    "rule_fingerprint, named_payments, absent_payments, distinct_spellings, "
    "resolved_spellings, excluded_spellings, exact_only_spellings, resolved_payments, "
    "excluded_payments) VALUES (:t, :id, :rule, :fingerprint, :named_payments, "
    ":absent_payments, :distinct_spellings, :resolved_spellings, :excluded_spellings, "
    ":exact_only_spellings, :resolved_payments, :excluded_payments) "
    "ON CONFLICT (tenant_id, manifest_id, rule_version) DO NOTHING RETURNING manifest_id"
)
_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, before_state, after_state) VALUES (:t, 'SERVICE', :actor, "
    "'supplier.resolved', 'source_manifest', :id, 'SUCCEEDED', 'PENDING', 'RESOLVED')"
)
# Verified versions without a completion record, oldest first observation first. The
# observation ordinal counts within one month, so the first successful run's finish
# time orders versions across months; the id breaks ties.
_BACKLOG = text(
    "SELECT r.manifest_id FROM spa.import_run r "
    "JOIN spa.source_manifest m ON m.tenant_id = r.tenant_id AND m.id = r.manifest_id "
    "WHERE r.tenant_id = :t AND r.observation_seq IS NOT NULL "
    "AND (m.status = 'VERIFIED' OR m.raw_disposition = 'VERIFIED_DELETED') "
    "AND NOT EXISTS (SELECT 1 FROM spa.supplier_resolution s WHERE s.tenant_id = r.tenant_id "
    "AND s.manifest_id = r.manifest_id AND s.rule_version = :rule) "
    "GROUP BY r.manifest_id ORDER BY min(r.finished_at), r.manifest_id LIMIT :limit"
)

_T = TypeVar("_T")


def _verified(status: str, disposition: str | None) -> bool:
    return status == "VERIFIED" or (status == "RAW_DELETED" and disposition == "VERIFIED_DELETED")


def _counts(row: Any) -> Counts:
    return Counts(
        row.named_payments,
        row.absent_payments,
        row.distinct_spellings,
        row.resolved_spellings,
        row.excluded_spellings,
        row.exact_only_spellings,
        row.resolved_payments,
        row.excluded_payments,
    )


async def _matches(
    connection: AsyncConnection, tenant_id: UUID, rule: str, chunk: Sequence[Spelling]
) -> bool:
    # Every alias and key the chunk needs, committed exactly as this rule computes them.
    # Missing is False; present but different is a rule mismatch, never overwritten.
    names = [s.name for s in chunk]
    keys = sorted({s.key for s in chunk if s.key is not None})
    base = {"t": tenant_id, "rule": rule}
    aliases = {
        r.exact_name: r for r in await connection.execute(_READ_ALIASES, {**base, "names": names})
    }
    stored = {r.name_key: r for r in await connection.execute(_READ_KEYS, {**base, "keys": keys})}
    suppliers = {
        r.origin_key: r.id
        for r in await connection.execute(_READ_SUPPLIERS, {**base, "keys": keys})
    }
    complete = True
    for s in chunk:
        alias = aliases.get(s.name)
        if alias is None:
            complete = False
            continue
        if (alias.name_key, alias.mode, alias.exclusion) != (s.key, s.mode.value, s.exclusion):
            raise RuleMismatchError
        if s.key is None:
            continue
        key = stored.get(s.key)
        if key is None:
            complete = False
            continue
        if (key.exclusion == "PLACEHOLDER") != s.placeholder or (
            s.key not in suppliers
        ) != s.placeholder:
            raise RuleMismatchError
    return complete


class PostgresSupplierStore:
    """The worker's supplier-resolution transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    async def names(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> VersionNames:
        """Read a verified version's distinct named spellings and absent count.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.
            rule (str): The rule version.

        Returns:
            VersionNames: The spellings (empty when already resolved).

        Raises:
            VersionNotFoundError: No such version in this tenant.
            VersionNotVerifiedError: It isn't verified.
            TenantInactiveError: The tenant isn't ACTIVE.
        """
        key = {"t": tenant_id, "id": manifest_id, "rule": rule}
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            version = (await connection.execute(_VERSION, key)).first()
            if version is None:
                raise VersionNotFoundError
            if not _verified(version.status, version.raw_disposition):
                raise VersionNotVerifiedError
            if (await connection.execute(_DONE, key)).first() is not None:
                return VersionNames((), 0, resolved=True)
            rows = (await connection.execute(_NAMES, key)).all()
            absent = (await connection.execute(_ABSENT, key)).scalar_one()
        named = tuple(Named(r.name, r.first_record, r.payments) for r in rows)
        return VersionNames(named, absent, resolved=False)

    async def write(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, chunk: Sequence[Spelling]
    ) -> Written:
        """Write one chunk's keys, suppliers and aliases, then check them, atomically.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version (the aliases' first-seen provenance).
            rule (str): The rule version.
            chunk (Sequence[Spelling]): Distinct spellings, keyed.

        Returns:
            Written: What this transaction created.

        Raises:
            RuleMismatchError: A stored alias or key disagrees (rolled back).
            TenantInactiveError: The tenant isn't ACTIVE (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """
        return await self._atomic(lambda c: self._write(c, tenant_id, manifest_id, rule, chunk))

    async def confirm(self, tenant_id: UUID, rule: str, chunk: Sequence[Spelling]) -> bool:
        """Say whether everything the chunk needs is committed exactly as expected.

        Args:
            tenant_id (UUID): The tenant.
            rule (str): The rule version.
            chunk (Sequence[Spelling]): The chunk whose commit was lost.

        Returns:
            bool: True only if every alias and key is present and matches.

        Raises:
            RuleMismatchError: Something present disagrees with the rule.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            return await _matches(connection, tenant_id, rule, chunk)

    async def complete(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, fingerprint: str, counts: Counts
    ) -> bool:
        """Publish the version as resolved, with its one audit row.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.
            rule (str): The rule version.
            fingerprint (str): The frozen rule's fingerprint.
            counts (Counts): The counts; the database recomputes and must match them.

        Returns:
            bool: True if this call published it; False if it already was (no audit).

        Raises:
            TenantInactiveError: The tenant isn't ACTIVE (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """

        async def work(connection: AsyncConnection) -> bool:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            params = {
                "t": tenant_id,
                "id": manifest_id,
                "rule": rule,
                "fingerprint": fingerprint,
                **{name: getattr(counts, name) for name in Counts.__slots__},
            }
            await require_statistics(connection, "resolve")
            if (await connection.execute(_COMPLETE, params)).first() is None:
                return False
            await connection.execute(_AUDIT, {"t": tenant_id, "id": manifest_id,
                                              "actor": RESOLVE_ACTOR})  # fmt: skip
            return True

        return await self._atomic(work)

    async def completed(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> Completion | None:
        """Return the committed completion record, if any.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.
            rule (str): The rule version.

        Returns:
            Completion | None: Its fingerprint and counts, or None when not published.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            row = (
                await connection.execute(_DONE, {"t": tenant_id, "id": manifest_id, "rule": rule})
            ).first()
        return None if row is None else Completion(row.rule_fingerprint, _counts(row))

    async def backlog(self, tenant_id: UUID, rule: str, limit: int) -> list[UUID]:
        """Return verified versions without a completion record, oldest first.

        Args:
            tenant_id (UUID): The tenant.
            rule (str): The rule version.
            limit (int): At most this many.

        Returns:
            list[UUID]: Manifest ids.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            rows = await connection.execute(
                _BACKLOG, {"t": tenant_id, "rule": rule, "limit": limit}
            )
            return [r.manifest_id for r in rows]

    async def _atomic(self, work: Callable[[AsyncConnection], Awaitable[_T]]) -> _T:
        # One bounded transaction. An error once the commit has begun leaves its outcome
        # unknown, so it is never reported as a rollback.
        committing = False
        try:
            async with bounded(self._engine) as connection:
                done = await work(connection)
                committing = True  # leaving the block commits
        except (RuleMismatchError, TenantInactiveError):
            raise
        except Exception as exc:
            if committing:
                raise CommitUnknownError from exc
            raise
        return done

    @staticmethod
    async def _write(
        connection: AsyncConnection,
        tenant_id: UUID,
        manifest_id: UUID,
        rule: str,
        chunk: Sequence[Spelling],
    ) -> Written:
        await use_tenant(connection, tenant_id)
        await require_active(connection, tenant_id)
        await require_statistics(connection, "resolve")  # each chunk is its own commit
        base = {"t": tenant_id, "rule": rule}
        wanted: dict[str, bool] = {}  # key -> placeholder
        for s in chunk:
            if s.key is not None:
                wanted[s.key] = s.placeholder
        keys = sorted(wanted)
        created = {
            r.name_key: r.exclusion
            for r in await connection.execute(
                _INSERT_KEYS,
                {
                    **base,
                    "keys": keys,
                    "exclusions": ["PLACEHOLDER" if wanted[k] else None for k in keys],
                },
            )
        }
        # One supplier per key this transaction created, unless the key is excluded.
        new = sorted(k for k, exclusion in created.items() if exclusion is None)
        if new:
            await connection.execute(
                _INSERT_SUPPLIERS, {**base, "ids": [uuid4() for _ in new], "keys": new}
            )
        ordered = sorted(chunk, key=lambda s: s.name)
        inserted = await connection.execute(
            _INSERT_ALIASES,
            {
                **base,
                "id": manifest_id,
                "names": [s.name for s in ordered],
                "keys": [s.key for s in ordered],
                "methods": [
                    "NO_KEY" if s.key is None else "NEW_KEY" if s.key in created else "JOINED_KEY"
                    for s in ordered
                ],
                "modes": [s.mode.value for s in ordered],
                "exclusions": [s.exclusion for s in ordered],
                "records": [s.first_record for s in ordered],
            },
        )
        if not await _matches(connection, tenant_id, rule, chunk):
            raise RuleMismatchError  # a concurrent writer can't leave a gap: never expected
        return Written(len(created), len(new), inserted.rowcount)
