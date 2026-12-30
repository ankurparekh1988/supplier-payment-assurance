"""PostgreSQL store for supplier identity evidence, as the worker (SPA-15).

Short transactions (2 s per statement and lock wait, 10 s overall), each under the
tenant's service context; writes check the tenant is ACTIVE first. Every row is
immutable. A link version is the next integer after the current one: a racing writer
that took it first wins, and this one is refused with nothing written.
"""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from spa.app.screening import (
    CheckRecord,
    ConcurrentLinkError,
    LatestChecks,
    Link,
    Method,
    Outcome,
    Profile,
    Supplier,
)
from spa.db.outbox import bounded
from spa.db.source_scope import require_active, use_tenant
from spa.domain.screening import RULE_VERSION
from spa.domain.supplier_names import RULE_VERSION as NAME_RULE

_SPELLINGS = (
    "SELECT s.id, a.exact_name FROM spa.supplier s JOIN spa.supplier_alias a "
    "ON a.tenant_id = s.tenant_id AND a.rule_version = s.origin_rule_version "
    "AND a.name_key = s.origin_key "
    "WHERE s.tenant_id = :t AND s.origin_rule_version = :name_rule"
)
_SUPPLIER = text(_SPELLINGS + ' AND s.id = :s ORDER BY a.exact_name COLLATE "C"')
_SUPPLIERS = text(_SPELLINGS + ' ORDER BY s.id, a.exact_name COLLATE "C"')
_INSERT_CHECK = text(
    "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
    "query, company_number, company_name, raw_status, previous_names, incorporated_on, "
    "dissolved_on, postcode, candidates, incomplete, response_sha256, restricted_class) "
    "VALUES (:t, :id, :s, :kind, :outcome, :rule, :query, :number, :name, :status, "
    "CAST(:previous AS text[]), :incorporated, :dissolved, :postcode, "
    "CAST(:candidates AS jsonb), :incomplete, :digest, 'STANDARD')"
)
_LINK = text(
    "SELECT supplier_id, version, action, method, company_number, profile_check_id "
    "FROM spa.supplier_company WHERE tenant_id = :t "
    "AND supplier_id = :s ORDER BY version DESC LIMIT 1"
)
_LINKS = text(
    "SELECT DISTINCT ON (supplier_id) supplier_id, version, action, method, company_number, "
    "profile_check_id FROM spa.supplier_company "
    "WHERE tenant_id = :t ORDER BY supplier_id, version DESC"
)
_LATEST = text(
    "SELECT DISTINCT ON (supplier_id) supplier_id, outcome, incomplete FROM spa.company_check "
    "WHERE tenant_id = :t AND (CAST(:kind AS text) IS NULL OR kind = :kind) "
    "ORDER BY supplier_id, checked_at DESC, id"
)
# The latest profile read per supplier and requested number (the query holds it).
_LATEST_PROFILES = text(
    "SELECT DISTINCT ON (supplier_id, query) supplier_id, query, id, outcome "
    "FROM spa.company_check WHERE tenant_id = :t AND kind = 'PROFILE' "
    "ORDER BY supplier_id, query, checked_at DESC, id"
)
_PROFILE = text(
    "SELECT company_number, company_name, raw_status, incorporated_on, dissolved_on, "
    "postcode, previous_names, response_sha256 FROM spa.company_check "
    "WHERE tenant_id = :t AND id = :id AND kind = 'PROFILE' AND outcome = 'FOUND'"
)
_INSERT_LINK = text(
    "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, method, "
    "company_number, profile_check_id, rule_version, restricted_class) VALUES (:t, :s, "
    ":version, :action, :method, :number, :profile, :rule, 'STANDARD')"
)
# A racing writer took the version (unique), or the history moved under this one (the
# unlink guard): either way nothing here committed.
_RACE = {"23505", "P0001"}


def _link(row: Any) -> Link:
    linked = row.action == "LINK"
    return Link(
        row.version, linked, row.company_number,
        Method(row.method) if row.method else None, row.profile_check_id,
    )  # fmt: skip


def _grouped(rows: Sequence[Any]) -> list[Supplier]:
    found: dict[UUID, list[str]] = {}
    for row in rows:
        found.setdefault(row.id, []).append(row.exact_name)
    return [Supplier(k, tuple(v)) for k, v in found.items()]


def _sqlstate(exc: DBAPIError) -> str | None:
    state = getattr(exc.orig, "sqlstate", None)
    return state if isinstance(state, str) else None


class PostgresCompanyStore:
    """The worker's company-evidence transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    async def supplier(self, tenant_id: UUID, supplier_id: UUID) -> Supplier | None:
        """Read one supplier and its spellings.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            Supplier | None: None if not in this tenant.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            params = {"t": tenant_id, "s": supplier_id, "name_rule": NAME_RULE}
            rows = (await connection.execute(_SUPPLIER, params)).all()
        grouped = _grouped(rows)
        return grouped[0] if grouped else None

    async def suppliers(self, tenant_id: UUID) -> list[Supplier]:
        """Read every supplier of the tenant with its spellings.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            list[Supplier]: By supplier id.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            params = {"t": tenant_id, "name_rule": NAME_RULE}
            rows = (await connection.execute(_SUPPLIERS, params)).all()
        return _grouped(rows)

    async def record(self, tenant_id: UUID, supplier_id: UUID, check: CheckRecord) -> UUID:
        """Record one check.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            check (CheckRecord): The check.

        Returns:
            UUID: The new check's id.
        """
        check_id = uuid4()
        p = check.profile
        candidates = [
            {"number": c.number, "name": c.name, "status": c.status, "score": c.score,
             "exact": c.exact}
            for c in check.candidates
        ]  # fmt: skip
        params = {
            "t": tenant_id, "id": check_id, "s": supplier_id, "kind": check.kind.value,
            "outcome": check.outcome.value, "rule": RULE_VERSION, "query": check.query,
            "number": p.number if p else None, "name": p.name if p else None,
            "status": p.status if p else None,
            "previous": list(p.previous_names) if p else None,
            "incorporated": p.incorporated_on if p else None,
            "dissolved": p.dissolved_on if p else None, "postcode": p.postcode if p else None,
            "candidates": json.dumps(candidates), "incomplete": check.incomplete,
            "digest": check.digest,
        }  # fmt: skip
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            await require_active(connection, tenant_id)
            await connection.execute(_INSERT_CHECK, params)
        return check_id

    async def link(self, tenant_id: UUID, supplier_id: UUID) -> Link | None:
        """Return the supplier's current link version.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            Link | None: None if never linked.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            row = (await connection.execute(_LINK, {"t": tenant_id, "s": supplier_id})).first()
        return None if row is None else _link(row)

    async def links(self, tenant_id: UUID) -> dict[UUID, Link]:
        """Return every supplier's current link version.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            dict[UUID, Link]: By supplier.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            rows = (await connection.execute(_LINKS, {"t": tenant_id})).all()
        return {r.supplier_id: _link(r) for r in rows}

    async def latest(self, tenant_id: UUID) -> dict[UUID, LatestChecks]:
        """Return every checked supplier's latest check and latest search outcomes.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            dict[UUID, LatestChecks]: By supplier.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            last = (await connection.execute(_LATEST, {"t": tenant_id, "kind": None})).all()
            search = (await connection.execute(_LATEST, {"t": tenant_id, "kind": "SEARCH"})).all()
            reads = (await connection.execute(_LATEST_PROFILES, {"t": tenant_id})).all()
        searches = {r.supplier_id: r for r in search}
        profiles: dict[UUID, dict[str, tuple[UUID, Outcome]]] = {}
        for r in reads:
            profiles.setdefault(r.supplier_id, {})[r.query] = (r.id, Outcome(r.outcome))
        found: dict[UUID, LatestChecks] = {}
        for r in last:
            s = searches.get(r.supplier_id)
            found[r.supplier_id] = LatestChecks(
                Outcome(r.outcome), Outcome(s.outcome) if s else None,
                bool(s.incomplete) if s else False, profiles.get(r.supplier_id, {}),
            )  # fmt: skip
        return found

    async def profile(self, tenant_id: UUID, check_id: UUID) -> Profile | None:
        """Return the facts of one found profile check.

        Args:
            tenant_id (UUID): The tenant.
            check_id (UUID): The profile check.

        Returns:
            Profile | None: None unless it is a found profile of this tenant.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            r = (await connection.execute(_PROFILE, {"t": tenant_id, "id": check_id})).first()
        if r is None:
            return None
        return Profile(
            r.company_number, r.company_name, r.raw_status, r.incorporated_on, r.dissolved_on,
            r.postcode, tuple(r.previous_names), r.response_sha256,
        )  # fmt: skip

    async def write_link(self, tenant_id: UUID, supplier_id: UUID, link: Link) -> None:
        """Insert one link version.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            link (Link): The version to write.

        Raises:
            ConcurrentLinkError: Another writer took this version, or moved the history.
        """
        params = {
            "t": tenant_id, "s": supplier_id, "version": link.version,
            "action": "LINK" if link.linked else "UNLINK",
            "method": link.method.value if link.method else None, "number": link.number,
            "profile": link.profile_check_id, "rule": RULE_VERSION,
        }  # fmt: skip
        try:
            async with bounded(self._engine) as connection:
                await use_tenant(connection, tenant_id)
                await require_active(connection, tenant_id)
                await connection.execute(_INSERT_LINK, params)
        except DBAPIError as exc:
            if _sqlstate(exc) in _RACE:
                raise ConcurrentLinkError from None
            raise
