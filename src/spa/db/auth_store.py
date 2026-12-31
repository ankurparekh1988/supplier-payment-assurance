"""PostgreSQL implementation of the authentication store, on the ``spa_app`` identity.

Lock order: membership (``auth.lock_my_membership()``) first. Requests then touch only
``user_session``; step-up completion takes ``step_up_challenge`` before ``user_session``,
and challenge issue takes only ``step_up_challenge``, so no two paths lock the tables in
opposite orders. Lock waits are bounded by a transaction-local ``lock_timeout``, and
every time comes from the database clock.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.authz import HumanIdentity, Role
from spa.app.identity import (
    AuditEvent,
    ConsumedChallenge,
    EngagementRow,
    LiveSession,
    MembershipRow,
    SessionKey,
)
from spa.db import context
from spa.db.anomaly_cases import PostgresAnomalyCases
from spa.db.cases import PostgresCaseTransaction
from spa.db.investigations import PostgresInvestigations
from spa.db.outbox import PostgresRecoveryTransaction
from spa.db.screening_cases import PostgresScreeningCases
from spa.db.window_state import admit

# Idle limit from the service; the token must come from the session's latest sign-in or a
# later one (provider auth_time markers, compared exactly); challenges live 5 minutes.
_TOUCH = text(
    "UPDATE spa.user_session SET last_seen_at = clock_timestamp() "
    "WHERE tenant_id = :tenant_id AND directory_tid = :tid AND subject_oid = :oid AND sid = :sid "
    "AND last_seen_at > clock_timestamp() - CAST(:idle AS interval) "
    "AND fresh_auth_at <= CAST(:token_auth_time AS timestamptz) "
    "RETURNING fresh_auth_at, clock_timestamp()"
)
_ISSUE = text(
    "INSERT INTO spa.step_up_challenge (tenant_id, directory_tid, subject_oid, sid, "
    "nonce_hash, issued_at, expires_at) VALUES (:tenant_id, :tid, :oid, :sid, :hash, "
    "now(), now() + interval '5 minutes') "
    "ON CONFLICT (tenant_id, directory_tid, subject_oid, sid) DO UPDATE SET "
    "nonce_hash = EXCLUDED.nonce_hash, issued_at = EXCLUDED.issued_at, "
    "expires_at = EXCLUDED.expires_at, consumed_at = NULL"
)
# Matched by person, tenant and nonce, not by sid: a forced sign-in gets a new sid.
_CONSUME = text(
    "UPDATE spa.step_up_challenge SET consumed_at = clock_timestamp() "
    "WHERE tenant_id = :tenant_id AND directory_tid = :tid AND subject_oid = :oid "
    "AND nonce_hash = :hash AND consumed_at IS NULL AND expires_at > clock_timestamp() "
    "RETURNING issued_at, sid = :sid"
)
# Strictly newer only: replaying the same sign-in changes nothing. xmax = 0 on insert.
_START = text(
    "INSERT INTO spa.user_session (tenant_id, directory_tid, subject_oid, sid, "
    "fresh_auth_at) VALUES (:tenant_id, :tid, :oid, :sid, :auth_time) "
    "ON CONFLICT (tenant_id, directory_tid, subject_oid, sid) DO UPDATE SET "
    "fresh_auth_at = EXCLUDED.fresh_auth_at, last_seen_at = clock_timestamp() "
    "WHERE spa.user_session.fresh_auth_at < EXCLUDED.fresh_auth_at "
    "RETURNING xmax = 0"
)
_AUDIT_COLUMNS = (
    "SELECT id, occurred_at, actor_kind, actor_pseudonym, action, object_type, object_id, "
    "outcome, reason FROM spa.audit_event "
)
_AUDIT_FIRST = text(_AUDIT_COLUMNS + "ORDER BY occurred_at, id LIMIT :limit")
_AUDIT_AFTER = text(
    _AUDIT_COLUMNS + "WHERE (occurred_at, id) > (:after_at, :after_id) "
    "ORDER BY occurred_at, id LIMIT :limit"
)


def _key(key: SessionKey) -> dict[str, object]:
    return {
        "tenant_id": key.tenant_id,
        "tid": key.identity.tid,
        "oid": key.identity.oid,
        "sid": key.identity.sid,
    }


def _subject(identity: HumanIdentity) -> context.IdentityContext:
    return context.IdentityContext(subject_oid=identity.oid, directory_tid=identity.tid)


class PostgresAuthTransaction:
    """One transaction's authentication queries."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection whose transaction the store owns.

        Args:
            connection (AsyncConnection): Inside an open transaction.
        """
        self._connection = connection

    async def memberships(self, identity: HumanIdentity) -> list[MembershipRow]:
        """Live memberships across tenants, through the bootstrap function.

        Args:
            identity (HumanIdentity): The verified person.

        Returns:
            list[MembershipRow]: Their live memberships.
        """
        await context.apply(self._connection, _subject(identity))
        result = await self._connection.execute(
            text("SELECT tenant_id, role, engagement_id FROM auth.my_memberships()")
        )
        return [MembershipRow(*row) for row in result.all()]

    async def enter_tenant(
        self,
        identity: HumanIdentity,
        tenant_id: UUID,
        roles: frozenset[Role],
        engagement_id: UUID | None,
    ) -> EngagementRow | None:
        """Apply the tenant context; for an auditor, read and apply the engagement.

        Args:
            identity (HumanIdentity): The verified person.
            tenant_id (UUID): The selected tenant.
            roles (frozenset[Role]): Their live roles there.
            engagement_id (UUID | None): The auditor's engagement.

        Returns:
            EngagementRow | None: The engagement, or None for members or when it can't
            be read or used.
        """
        subject = _subject(identity)
        screening = Role.COMPLIANCE_REVIEWER in roles
        member = context.TenantContext(
            tenant_id, context.AuthMode.MEMBER, perm_screening=screening, subject=subject
        )
        await context.apply(self._connection, member)
        if engagement_id is None:
            return None
        # The engagement is read under the tenant policy, then the auditor context
        # replaces every key before any business query runs.
        # If it can't be used, fall back to the subject-only context: no tenant rows.
        row = (
            await self._connection.execute(
                text(
                    "SELECT id, period_start, period_end, record_classes "
                    "FROM spa.engagement WHERE id = :id"
                ),
                {"id": engagement_id},
            )
        ).one_or_none()
        if row is None:
            await context.apply(self._connection, subject)
            return None
        engagement = EngagementRow(
            row.id, row.period_start, row.period_end, tuple(row.record_classes)
        )
        try:
            scope = context.Engagement(
                row.id, row.period_start, row.period_end, frozenset(row.record_classes)
            )
        except ValueError:
            await context.apply(self._connection, subject)
            return None
        auditor = context.TenantContext(
            tenant_id, context.AuthMode.AUDITOR, engagement=scope, subject=subject
        )
        await context.apply(self._connection, auditor)
        return engagement

    async def lock_memberships(self) -> list[MembershipRow]:
        """Lock the caller's live memberships in the selected tenant until commit.

        Returns:
            list[MembershipRow]: The locked rows.
        """
        tenant = await self._connection.scalar(
            text("SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid")
        )
        result = await self._connection.execute(
            text("SELECT role, engagement_id FROM auth.lock_my_membership()")
        )
        return [MembershipRow(tenant, role, engagement_id) for role, engagement_id in result.all()]

    async def tenant_name(self) -> str | None:
        """Return the selected tenant's display name.

        Returns:
            str | None: The name, or None when the tenant has none.
        """
        name: str | None = await self._connection.scalar(
            text(
                "SELECT display_name FROM spa.tenant "
                "WHERE id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
            )
        )
        return name

    async def touch_session(
        self, key: SessionKey, token_auth_time: datetime, idle: timedelta
    ) -> LiveSession | None:
        """Extend a live session in one statement, or report that there is none.

        A token from a sign-in older than the session's latest fresh sign-in can't use
        it. Freshness itself is never changed here.

        Args:
            key (SessionKey): The session.
            token_auth_time (datetime): The access token's ``auth_time``.
            idle (timedelta): How long the session may go without a request.

        Returns:
            LiveSession | None: The session's freshness and the database clock.
        """
        params = {**_key(key), "token_auth_time": token_auth_time, "idle": idle}
        row = (await self._connection.execute(_TOUCH, params)).one_or_none()
        return LiveSession(row[0], row[1]) if row else None

    async def issue_challenge(self, key: SessionKey, nonce_hash: bytes) -> None:
        """Store a challenge for this key, replacing any earlier one.

        Args:
            key (SessionKey): Who and which sign-in the challenge is bound to.
            nonce_hash (bytes): SHA-256 of the nonce.
        """
        await self._connection.execute(_ISSUE, {**_key(key), "hash": nonce_hash})

    async def consume_challenge(
        self, key: SessionKey, nonce_hash: bytes
    ) -> ConsumedChallenge | None:
        """Consume, once, the person's live challenge in this tenant with this nonce.

        Args:
            key (SessionKey): The completing session; its sid may differ from the
                challenge's.
            nonce_hash (bytes): SHA-256 of the nonce from the ID token.

        Returns:
            ConsumedChallenge | None: The challenge, or None if nothing matched.
        """
        row = (
            await self._connection.execute(_CONSUME, {**_key(key), "hash": nonce_hash})
        ).one_or_none()
        return ConsumedChallenge(row[0], bool(row[1])) if row else None

    async def start_session(
        self, key: SessionKey, auth_time: datetime
    ) -> Literal["started", "renewed"] | None:
        """Create the session, or renew it, only for a strictly newer sign-in.

        Args:
            key (SessionKey): The session.
            auth_time (datetime): The verified sign-in time.

        Returns:
            Literal["started", "renewed"] | None: What happened; None if the stored
            sign-in is as new or newer.
        """
        inserted = await self._connection.scalar(_START, {**_key(key), "auth_time": auth_time})
        if inserted is None:
            return None
        return "started" if inserted else "renewed"

    async def now(self) -> datetime:
        """The database clock.

        Returns:
            datetime: ``clock_timestamp()``.
        """
        value: datetime = await self._connection.scalar(text("SELECT clock_timestamp()"))
        return value

    async def record(
        self,
        tenant_id: UUID,
        actor_pseudonym: str,
        action: str,
        object_type: str,
        reason: str | None = None,
    ) -> None:
        """Append a successful human action to the audit log.

        Args:
            tenant_id (UUID): The tenant.
            actor_pseudonym (str): The person's pseudonym.
            action (str): What happened.
            object_type (str): The kind of object.
            reason (str | None): A reason code, if any.
        """
        await self._connection.execute(
            text(
                "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, "
                "object_type, outcome, reason) VALUES (:tenant_id, 'HUMAN', :actor, :action, "
                ":object, 'SUCCEEDED', :reason)"
            ),
            {
                "tenant_id": tenant_id,
                "actor": actor_pseudonym,
                "action": action,
                "object": object_type,
                "reason": reason,
            },
        )

    async def audit_events(
        self, after: tuple[datetime, UUID] | None, limit: int
    ) -> list[AuditEvent]:
        """The selected tenant's events after the cursor, oldest first.

        Args:
            after (tuple[datetime, UUID] | None): The last event already seen.
            limit (int): Page size.

        Returns:
            list[AuditEvent]: The page.
        """
        if after is None:
            result = await self._connection.execute(_AUDIT_FIRST, {"limit": limit})
        else:
            params = {"limit": limit, "after_at": after[0], "after_id": after[1]}
            result = await self._connection.execute(_AUDIT_AFTER, params)
        return [AuditEvent(*row) for row in result.all()]

    def recovery(self) -> PostgresRecoveryTransaction:
        """Outbox recovery in this same transaction, after authorization.

        Returns:
            PostgresRecoveryTransaction: Recovery operations on this connection.
        """
        return PostgresRecoveryTransaction(self._connection)

    def cases(self) -> PostgresCaseTransaction:
        """Case reads and decisions in this same transaction, after authorization.

        Returns:
            PostgresCaseTransaction: Case operations on this connection.
        """
        return PostgresCaseTransaction(self._connection)

    def anomalies(self) -> PostgresAnomalyCases:
        """Anomaly case reads and decisions in this same transaction, after authorization.

        Returns:
            PostgresAnomalyCases: Anomaly case operations on this connection.
        """
        return PostgresAnomalyCases(self._connection)

    def investigations(self) -> PostgresInvestigations:
        """Investigation rows in this same transaction, after authorization.

        Returns:
            PostgresInvestigations: Investigation operations on this connection.
        """
        return PostgresInvestigations(self._connection)

    def screening(self) -> PostgresScreeningCases:
        """Screening case reads and decisions in this same transaction, after authorization.

        Returns:
            PostgresScreeningCases: Screening case operations on this connection.
        """
        return PostgresScreeningCases(self._connection)


class PostgresAuthStore:
    """Opens request transactions on the runtime engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the engine.

        Args:
            engine (AsyncEngine): The ``spa_app`` engine.
        """
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresAuthTransaction]:
        """A transaction that commits on success and rolls back on any exception.

        Yields:
            PostgresAuthTransaction: The queries.
        """
        async with self._engine.begin() as connection:
            await connection.execute(text("SET LOCAL lock_timeout = '2s'"))
            await admit(connection)
            yield PostgresAuthTransaction(connection)
