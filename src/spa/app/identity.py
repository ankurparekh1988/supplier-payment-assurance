"""Request authentication use cases: token → membership → Principal → session.

Everything after token verification runs in one database transaction: memberships are
read live, the tenant context is set from them, and the session is checked and touched.
Sensitive actions also lock the caller's memberships (``FOR SHARE``) so a concurrent
revocation waits for this transaction, and need a fresh sign-in recorded by step-up.

Sessions are created or renewed only by step-up completion, from a verified ID token
whose ``auth_time`` is newer than anything stored. Ordinary requests never create one.
"""

import base64
import hashlib
import hmac
import logging
import secrets
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from spa.app.authz import (
    SENSITIVE,
    EngagementScope,
    HumanIdentity,
    Permission,
    Principal,
    RecordClass,
    Role,
    require,
    require_fresh,
)
from spa.app.errors import (
    ForbiddenError,
    InvalidTokenError,
    KeysUnavailableError,
    NotFoundError,
    ReauthRequiredError,
    ServiceUnavailableError,
    TenantRequiredError,
    UnauthenticatedError,
)
from spa.app.rate_limit import StepUpLimiter

if TYPE_CHECKING:
    from spa.app.anomaly_cases import AnomalyTransaction
    from spa.app.cases import CaseTransaction
    from spa.app.investigations import InvestigationRows
    from spa.app.ops import RecoveryTransaction
    from spa.app.screening_cases import ScreeningCases

logger = logging.getLogger(__name__)

FRESH_SIGN_IN = timedelta(minutes=5)
"""How old a sign-in may be when step-up completes."""

CLOCK_SKEW = timedelta(seconds=60)
"""Allowed difference between the identity provider's clock and the database's."""

SIGN_IN_NONCE_LIFE = timedelta(minutes=10)
"""How long a person has to finish signing in: a password and MFA, unhurried."""

AUDIT_PAGE_MAX = 100


@dataclass(frozen=True, slots=True)
class AccessClaims:
    """What a verified delegated access token says about the caller.

    Attributes:
        oid (UUID): Object id.
        tid (UUID): Directory id.
        sid (str): Sign-in session id.
        replay_auth_time (datetime): The token's ``auth_time``: which sign-in it came
            from. Used only to keep tokens from an earlier sign-in off a session; never
            as proof of a fresh sign-in, which only step-up provides.
    """

    oid: UUID = field(repr=False)
    tid: UUID = field(repr=False)
    sid: str = field(repr=False)
    replay_auth_time: datetime


@dataclass(frozen=True, slots=True)
class IdClaims:
    """What a verified ID token from the step-up sign-in says.

    Attributes:
        oid (UUID): Object id.
        tid (UUID): Directory id.
        sid (str): Sign-in session id.
        nonce (str): The nonce the client sent with the sign-in.
        auth_time (datetime): When the person actually signed in.
    """

    oid: UUID = field(repr=False)
    tid: UUID = field(repr=False)
    sid: str = field(repr=False)
    nonce: str = field(repr=False)
    auth_time: datetime


class TokenVerifier(Protocol):
    """Verifies identity-provider tokens. Implemented by an adapter."""

    async def verify_access(self, raw: str) -> AccessClaims:
        """Verify a delegated access token for this API.

        Raises:
            InvalidTokenError: The token isn't acceptable.
            KeysUnavailableError: Signing keys couldn't be obtained.
        """

    async def verify_id(self, raw: str) -> IdClaims:
        """Verify an ID token issued to the web client.

        Raises:
            InvalidTokenError: The token isn't acceptable.
            KeysUnavailableError: Signing keys couldn't be obtained.
        """


@dataclass(frozen=True, slots=True)
class MembershipRow:
    """One live membership.

    Attributes:
        tenant_id (UUID): Tenant.
        role (str): Role name as stored.
        engagement_id (UUID | None): Auditors only.
    """

    tenant_id: UUID
    role: str
    engagement_id: UUID | None


@dataclass(frozen=True, slots=True)
class EngagementRow:
    """An engagement as stored.

    Attributes:
        id (UUID): Engagement id.
        period_start (date): First date in scope.
        period_end (date): Last date in scope.
        record_classes (tuple[str, ...]): Classes as stored.
    """

    id: UUID
    period_start: date
    period_end: date
    record_classes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SessionKey:
    """A session: one sign-in session of one person in one tenant.

    Attributes:
        tenant_id (UUID): Tenant.
        identity (HumanIdentity): The person and their sign-in session.
    """

    tenant_id: UUID
    identity: HumanIdentity = field(repr=False)


@dataclass(frozen=True, slots=True)
class LiveSession:
    """A session that passed the idle check and was touched.

    Attributes:
        fresh_auth_at (datetime): Latest verified fresh sign-in.
        now (datetime): The database clock at the check.
    """

    fresh_auth_at: datetime
    now: datetime


@dataclass(frozen=True, slots=True)
class ConsumedChallenge:
    """A challenge that was just consumed.

    Attributes:
        issued_at (datetime): When it was issued.
        same_sign_in (bool): Whether it was issued to the sign-in session completing it.
    """

    issued_at: datetime
    same_sign_in: bool


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Bounded audit metadata; no names, tokens or business payloads.

    Attributes:
        id (UUID): Event id.
        occurred_at (datetime): Database time of the event.
        actor_kind (str): HUMAN, SERVICE or SYSTEM.
        actor_pseudonym (str): Keyed pseudonym or service name.
        action (str): What happened.
        object_type (str): The kind of object.
        object_id (UUID | None): The object, if any.
        outcome (str): SUCCEEDED, REFUSED or FAILED.
        reason (str | None): A reason code.
    """

    id: UUID
    occurred_at: datetime
    actor_kind: str
    actor_pseudonym: str
    action: str
    object_type: str
    object_id: UUID | None
    outcome: str
    reason: str | None


class AuthTransaction(Protocol):
    """Database operations inside one transaction. Implemented in ``spa.db``."""

    async def memberships(self, identity: HumanIdentity) -> list[MembershipRow]:
        """Live memberships of this person in every tenant (bootstrap context)."""

    async def enter_tenant(
        self,
        identity: HumanIdentity,
        tenant_id: UUID,
        roles: frozenset[Role],
        engagement_id: UUID | None,
    ) -> EngagementRow | None:
        """Set the tenant context; for an auditor, read and apply the engagement.

        Returns:
            EngagementRow | None: The auditor's engagement, None for members or when it
            can't be read.
        """

    async def lock_memberships(self) -> list[MembershipRow]:
        """Lock and return the caller's live memberships in the selected tenant."""

    async def touch_session(
        self, key: SessionKey, token_auth_time: datetime, idle: timedelta
    ) -> LiveSession | None:
        """Extend a live session, unless idle longer than ``idle`` or the token is older.

        Never changes the session's freshness.
        """

    async def issue_challenge(self, key: SessionKey, nonce_hash: bytes) -> None:
        """Store a new challenge for this key, replacing any earlier one."""

    async def consume_challenge(
        self, key: SessionKey, nonce_hash: bytes
    ) -> ConsumedChallenge | None:
        """Consume, once, the live challenge with this nonce for this person and tenant.

        The challenge may have been issued to an earlier sign-in session (``sid``) of
        the same person: Entra starts a new one on a forced sign-in.
        """

    async def start_session(
        self, key: SessionKey, auth_time: datetime
    ) -> Literal["started", "renewed"] | None:
        """Create or renew the session if ``auth_time`` is newer than the stored one."""

    async def now(self) -> datetime:
        """The database clock."""

    async def tenant_name(self) -> str | None:
        """The selected tenant's display name, if it has one."""

    async def record(
        self,
        tenant_id: UUID,
        actor_pseudonym: str,
        action: str,
        object_type: str,
        reason: str | None = None,
    ) -> None:
        """Append a successful human action to the audit log."""

    async def audit_events(
        self, after: tuple[datetime, UUID] | None, limit: int
    ) -> list[AuditEvent]:
        """The selected tenant's audit events in (occurred_at, id) order."""

    def recovery(self) -> "RecoveryTransaction":
        """Outbox recovery operations in this same transaction."""

    def cases(self) -> "CaseTransaction":
        """Case reads and decisions in this same transaction, after authorization."""

    def anomalies(self) -> "AnomalyTransaction":
        """Anomaly case reads and decisions in this same transaction, after authorization."""

    def investigations(self) -> "InvestigationRows":
        """Investigation rows in this same transaction, after authorization."""

    def screening(self) -> "ScreeningCases":
        """Screening case reads and decisions in this same transaction, after authorization."""


class AuthStore(Protocol):
    """Opens transactions on the runtime database identity."""

    def transaction(self) -> AbstractAsyncContextManager[AuthTransaction]:
        """A transaction that commits on success and rolls back on any exception."""


class Pseudonyms:
    """Keyed, stable pseudonyms for people: ``s1:`` + base64url(HMAC-SHA256).

    The input is domain-separated and canonical (lower-case UUIDs), so the same person
    always maps to the same value under one key, and a different key gives unrelated
    values. Rotating the key breaks continuity with earlier pseudonyms.
    """

    def __init__(self, key: bytes) -> None:
        """Keep the key.

        Args:
            key (bytes): At least 32 random bytes.

        Raises:
            ValueError: If the key is too short.
        """
        if len(key) < 32:
            raise ValueError("pseudonym key must be at least 32 bytes")
        self._key = key

    def __repr__(self) -> str:
        """Never show the key."""
        return "Pseudonyms(<key>)"

    def of(self, identity: HumanIdentity) -> str:
        """Return the person's pseudonym.

        Args:
            identity (HumanIdentity): A verified identity.

        Returns:
            str: ``s1:`` followed by 43 base64url characters.
        """
        message = f"spa.subject.v1|{identity.tid}|{identity.oid}".encode()
        digest = hmac.new(self._key, message, hashlib.sha256).digest()
        return "s1:" + base64.urlsafe_b64encode(digest).decode().rstrip("=")


class SignInNonces:
    """Nonces for a sign-in that hasn't happened yet, so one trip can start a session.

    Before signing in there is no person to store a challenge for, so the server signs the
    nonce and its time instead and keeps nothing. It proves the sign-in was made for this
    server and since then; Microsoft's ID token binds it to the person. A proof still works
    once: it is accepted only from a member of one tenant, whose session only ever starts
    from a sign-in newer than its last.
    """

    def __init__(self, key: bytes) -> None:
        """Keep the key.

        Args:
            key (bytes): At least 32 random bytes; the pseudonym key, under its own label.

        Raises:
            ValueError: If the key is too short.
        """
        if len(key) < 32:
            raise ValueError("sign-in nonce key must be at least 32 bytes")
        self._key = key

    def __repr__(self) -> str:
        """Never show the key."""
        return "SignInNonces(<key>)"

    def _mac(self, body: str) -> str:
        message = f"spa.sign-in-nonce.v1|{body}".encode()
        digest = hmac.new(self._key, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def issue(self, now: datetime) -> str:
        """Sign a new nonce.

        Args:
            now (datetime): The current time.

        Returns:
            str: ``<unix seconds>.<random>.<signature>``.
        """
        body = f"{int(now.timestamp())}.{secrets.token_urlsafe(24)}"
        return f"{body}.{self._mac(body)}"

    def issued_at(self, nonce: str, now: datetime) -> datetime | None:
        """When a live nonce of ours was issued.

        Args:
            nonce (str): The nonce from a verified ID token.
            now (datetime): The database clock.

        Returns:
            datetime | None: Its time, or None if it isn't ours or isn't live.
        """
        body, _, mac = nonce.rpartition(".")
        if not hmac.compare_digest(mac.encode(), self._mac(body).encode()):
            return None
        issued = datetime.fromtimestamp(int(body.partition(".")[0]), UTC)
        return issued if issued - CLOCK_SKEW <= now <= issued + SIGN_IN_NONCE_LIFE else None


@dataclass(frozen=True, slots=True)
class Authorized:
    """An authorized request, still inside its transaction.

    Attributes:
        principal (Principal): The caller.
        now (datetime): The database clock at authorization.
        transaction (AuthTransaction): For the use case's own reads.
    """

    principal: Principal
    now: datetime
    transaction: AuthTransaction = field(repr=False)


def _hash(nonce: str) -> bytes:
    # Only the hash is stored; comparing hashes of a 256-bit secret leaks nothing useful.
    return hashlib.sha256(nonce.encode()).digest()


# The default idle limit; deployments set their own (SPA_SESSION_IDLE_MINUTES).
IDLE_LIMIT = timedelta(minutes=15)


class IdentityService:
    """The authentication and authorization use cases behind every API route."""

    def __init__(
        self,
        verifier: TokenVerifier,
        store: AuthStore,
        pseudonyms: Pseudonyms,
        limiter: StepUpLimiter | None = None,
        *,
        idle: timedelta = IDLE_LIMIT,
        nonces: SignInNonces | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            verifier (TokenVerifier): Verifies access and ID tokens.
            store (AuthStore): The runtime database.
            pseudonyms (Pseudonyms): Pseudonyms for audit and logs.
            limiter (StepUpLimiter | None): Step-up rate limits; the defaults if None.
            idle (timedelta): A session ends after this long without a request.
            nonces (SignInNonces | None): Signs sign-in nonces; a key of this process's own
                if None, which other replicas wouldn't accept.
        """
        self.idle = idle
        self._verifier = verifier
        self._store = store
        self._pseudonyms = pseudonyms
        self._limiter = StepUpLimiter() if limiter is None else limiter
        self._nonces = nonces or SignInNonces(secrets.token_bytes(32))

    @asynccontextmanager
    async def authorize(
        self, token: str, tenant_header: str | None, permission: Permission | None = None
    ) -> AsyncIterator[Authorized]:
        """Authenticate, select the tenant, check the session and the permission.

        The transaction stays open while the caller's block runs, and commits when it
        ends without an exception. A refused request rolls back, so it never extends
        the session.

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header, if sent.
            permission (Permission | None): What the use case needs; a sensitive one
                also locks memberships and needs a fresh sign-in.

        Yields:
            Authorized: The principal and the open transaction.

        Raises:
            AuthError: A subclass naming why the request is refused.
        """
        claims = await self._verify_access(token)
        async with self._store.transaction() as tx:
            principal, mine = await self._enter(tx, claims, tenant_header)
            sensitive = permission in SENSITIVE
            if sensitive:
                await self._recheck_locked(tx, mine)
            key = SessionKey(principal.tenant_id, _human(principal))
            session = await tx.touch_session(key, claims.replay_auth_time, self.idle)
            if session is None:
                raise ReauthRequiredError("no live session")
            principal = replace(principal, step_up_at=session.fresh_auth_at)
            if permission is not None:
                try:
                    require(principal, permission)
                except ForbiddenError:
                    logger.info(
                        "permission denied: %s for %s",
                        permission.value,
                        principal.subject_pseudonym,
                    )
                    raise
                if sensitive:
                    require_fresh(principal, session.now)
            yield Authorized(principal, session.now, tx)

    def sign_in_nonce(self) -> str:
        """A nonce for a sign-in about to start; nothing is stored and nobody is known yet.

        Returns:
            str: The nonce, live for :data:`SIGN_IN_NONCE_LIFE`.
        """
        return self._nonces.issue(datetime.now(UTC))

    async def issue_challenge(self, token: str, tenant_header: str | None) -> str:
        """Start a step-up: a one-use nonce bound to this person, sign-in and tenant.

        Needs a valid token and a live membership, but no session: this is how the
        first session is created.

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header, if sent.

        Returns:
            str: The nonce, shown once; only its hash is stored.
        """
        claims = await self._verify_access(token)
        # Limited on the verified subject, before any database work.
        self._limiter.take((claims.tid, claims.oid))
        nonce = secrets.token_urlsafe(32)
        async with self._store.transaction() as tx:
            principal, _ = await self._enter(tx, claims, tenant_header)
            key = SessionKey(principal.tenant_id, _human(principal))
            await tx.issue_challenge(key, _hash(nonce))
        return nonce

    async def complete_step_up(self, token: str, tenant_header: str | None, id_token: str) -> None:
        """Finish a step-up: verify the fresh sign-in and start or renew the session.

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header, if sent.
            id_token (str): The ID token from the interactive sign-in.

        Raises:
            UnauthenticatedError: If the proof doesn't match, is stale, or was used before.
            TenantRequiredError: If a sign-in's proof comes from a member of several tenants.
        """
        claims = await self._verify_access(token)
        self._limiter.take((claims.tid, claims.oid))
        try:
            proof = await self._verifier.verify_id(id_token)
        except InvalidTokenError as exc:
            raise UnauthenticatedError(f"id token refused: {exc}") from None
        except KeysUnavailableError:
            raise ServiceUnavailableError("signing keys unavailable") from None
        if (proof.oid, proof.tid, proof.sid) != (claims.oid, claims.tid, claims.sid):
            raise UnauthenticatedError("id token is for a different person or sign-in session")
        # Both tokens must come from the same sign-in event, or the new session could not
        # be used by the token that completed it (or could be used by an older one).
        if proof.auth_time != claims.replay_auth_time:
            raise UnauthenticatedError("access and id tokens are from different sign-ins")
        async with self._store.transaction() as tx:
            now = await tx.now()
            issued_at = self._nonces.issued_at(proof.nonce, now)
            # A sign-in nonce names no tenant, so its proof can't choose one: it would work
            # once in each. Someone with several needs a challenge, which is bound to its own.
            principal, mine = await self._enter(
                tx, claims, tenant_header, only_tenant=issued_at is not None
            )
            await self._recheck_locked(tx, mine)
            key = SessionKey(principal.tenant_id, _human(principal))
            # The proof's sid already equals the completing token's; the challenge may
            # name the sign-in session that requested it, which a forced sign-in replaces.
            rebound = None
            if issued_at is None:  # not a sign-in's nonce, so a stored challenge's
                consumed = await tx.consume_challenge(key, _hash(proof.nonce))
                if consumed is None:
                    raise UnauthenticatedError("no live matching challenge")
                issued_at = consumed.issued_at
                rebound = None if consumed.same_sign_in else "new_sign_in_session"
            if not (now - FRESH_SIGN_IN <= proof.auth_time <= now + CLOCK_SKEW):
                raise UnauthenticatedError("sign-in is not fresh")
            if proof.auth_time < issued_at - CLOCK_SKEW:
                raise UnauthenticatedError("sign-in predates the challenge")
            outcome = await tx.start_session(key, proof.auth_time)
            if outcome is None:
                raise UnauthenticatedError("sign-in is not newer than the session's")
            pseudonym = principal.subject_pseudonym
            await tx.record(principal.tenant_id, pseudonym, f"session.{outcome}", "user_session")
            await tx.record(
                principal.tenant_id, pseudonym, "step_up.completed", "user_session", rebound
            )

    async def audit_events(
        self,
        token: str,
        tenant_header: str | None,
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> list[AuditEvent]:
        """Read the selected tenant's audit log (admin only).

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header, if sent.
            after (tuple[datetime, UUID] | None): Keyset cursor: the last event seen.
            limit (int): Page size, 1 to 100.

        Returns:
            list[AuditEvent]: The next page.
        """
        if not 1 <= limit <= AUDIT_PAGE_MAX:
            raise ValueError("limit must be between 1 and 100")
        async with self.authorize(token, tenant_header, Permission.AUDIT_READ) as request:
            return await request.transaction.audit_events(after, limit)

    async def _verify_access(self, token: str) -> AccessClaims:
        # Before any transaction: a key fetch must never hold database locks.
        try:
            return await self._verifier.verify_access(token)
        except InvalidTokenError as exc:
            raise UnauthenticatedError(f"access token refused: {exc}") from None
        except KeysUnavailableError:
            raise ServiceUnavailableError("signing keys unavailable") from None

    async def _enter(
        self,
        tx: AuthTransaction,
        claims: AccessClaims,
        tenant_header: str | None,
        *,
        only_tenant: bool = False,
    ) -> tuple[Principal, list[MembershipRow]]:
        identity = HumanIdentity(claims.oid, claims.tid, claims.sid)
        rows = await tx.memberships(identity)
        if only_tenant and len({row.tenant_id for row in rows}) > 1:
            raise TenantRequiredError("several tenants for one sign-in proof")
        tenant_id = _select_tenant(rows, tenant_header)
        mine = [row for row in rows if row.tenant_id == tenant_id]
        roles = _roles(mine)
        auditor = Role.AUDITOR in roles
        if auditor and (roles != {Role.AUDITOR} or len(mine) != 1):
            # One engagement per auditor until an explicit selection contract exists.
            raise ForbiddenError("ambiguous auditor membership")
        engagement_id = mine[0].engagement_id if auditor else None
        row = await tx.enter_tenant(identity, tenant_id, roles, engagement_id)
        engagement = _scope(row) if auditor else None
        principal = Principal(
            identity=identity,
            subject_pseudonym=self._pseudonyms.of(identity),
            tenant_id=tenant_id,
            roles=roles,
            engagement=engagement,
        )
        return principal, mine

    @staticmethod
    async def _recheck_locked(tx: AuthTransaction, mine: Sequence[MembershipRow]) -> None:
        locked = await tx.lock_memberships()
        if sorted(map(_grant, locked)) != sorted(map(_grant, mine)):
            raise ForbiddenError("membership changed during the request")


def _grant(row: MembershipRow) -> tuple[str, str]:
    return (row.role, str(row.engagement_id))


def _human(principal: Principal) -> HumanIdentity:
    identity = principal.identity
    if not isinstance(identity, HumanIdentity):
        raise ForbiddenError("sessions belong to people")
    return identity


def _select_tenant(rows: Sequence[MembershipRow], header: str | None) -> UUID:
    tenants = {row.tenant_id for row in rows}
    if header is not None:
        try:
            chosen = UUID(header)
        except ValueError:
            raise NotFoundError("malformed tenant") from None
        if chosen not in tenants:
            raise NotFoundError("not a tenant of this subject")
        return chosen
    if not tenants:
        raise ForbiddenError("no live membership")
    if len(tenants) > 1:
        raise TenantRequiredError("several tenants")
    return next(iter(tenants))


def _roles(rows: Sequence[MembershipRow]) -> frozenset[Role]:
    try:
        return frozenset(Role(row.role) for row in rows)
    except ValueError:
        raise ForbiddenError("unknown role") from None


def _scope(row: EngagementRow | None) -> EngagementScope:
    if row is None:
        raise ForbiddenError("engagement unavailable")
    try:
        classes = frozenset(RecordClass(c) for c in row.record_classes)
    except ValueError:
        raise ForbiddenError("engagement has an unknown record class") from None
    if not classes:
        raise ForbiddenError("engagement has no record class")
    return EngagementScope(row.id, row.period_start, row.period_end, classes)
