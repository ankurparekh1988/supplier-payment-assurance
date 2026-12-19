"""Who may do what: roles, permissions, the matrix and the Principal (contract 4).

``require`` is the only place a permission is decided. The matrix is immutable and
written out in full; a change to it is a contract change. Permissions for features that
don't exist yet are named now and enforced as those features land.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID

from spa.app.errors import ForbiddenError, StepUpRequiredError


class Role(StrEnum):
    """The six FR-24 roles, as stored in ``membership.role``."""

    AP_CLERK = "ap_clerk"
    AP_APPROVER = "ap_approver"
    ASSURANCE_ANALYST = "assurance_analyst"
    COMPLIANCE_REVIEWER = "compliance_reviewer"
    AUDITOR = "auditor"
    ADMIN = "admin"


class Permission(StrEnum):
    """Actions a use case can require."""

    CASE_READ = "case.read"
    CASE_DECIDE = "case.decide"
    INVOICE_REGISTER = "invoice.register"
    INVOICE_READ = "invoice.read"
    HOLD_DECIDE = "hold.decide"
    SCREENING_READ = "screening.read"
    SCREENING_DECIDE = "screening.decide"
    INVESTIGATION_REQUEST = "investigation.request"
    EVIDENCE_EXPORT = "evidence.export"
    AUDIT_READ = "audit.read"
    MEMBERSHIP_MANAGE = "membership.manage"
    OUTBOX_RECOVER = "outbox.recover"


class RecordClass(StrEnum):
    """Record classes an auditor's engagement can cover; the database CHECK matches."""

    PAYMENT = "payment"
    SUPPLIER = "supplier"
    FLAG = "flag"
    CASE = "case"
    INVOICE = "invoice"
    DECISION = "decision"
    EVIDENCE = "evidence"


P = Permission
MATRIX: Mapping[Role, frozenset[Permission]] = MappingProxyType(
    {
        Role.AP_CLERK: frozenset({P.INVOICE_REGISTER, P.INVOICE_READ}),
        Role.AP_APPROVER: frozenset({P.CASE_READ, P.INVOICE_READ, P.HOLD_DECIDE}),
        Role.ASSURANCE_ANALYST: frozenset(
            {P.CASE_READ, P.CASE_DECIDE, P.INVOICE_READ, P.INVESTIGATION_REQUEST}
        ),
        # D4: compliance reviewers may request investigations, within case visibility.
        Role.COMPLIANCE_REVIEWER: frozenset(
            {P.CASE_READ, P.SCREENING_READ, P.SCREENING_DECIDE, P.INVESTIGATION_REQUEST}
        ),
        # Read-only, within the engagement; an export is a read-derived artifact.
        Role.AUDITOR: frozenset({P.CASE_READ, P.INVOICE_READ, P.EVIDENCE_EXPORT}),
        # Tenant administration and the audit log; no business data (separation of duties).
        # Replay and fail of background work are recovery, not business decisions.
        Role.ADMIN: frozenset({P.AUDIT_READ, P.MEMBERSHIP_MANAGE, P.OUTBOX_RECOVER}),
    }
)
"""Every role's permissions. Holding several member roles gives their union."""

SENSITIVE: frozenset[Permission] = frozenset(
    {
        P.CASE_DECIDE,
        P.HOLD_DECIDE,
        P.SCREENING_DECIDE,
        P.EVIDENCE_EXPORT,
        P.MEMBERSHIP_MANAGE,
        P.OUTBOX_RECOVER,
    }
)
"""Permissions that also need a fresh sign-in (``require_fresh``)."""

FRESH_FOR = timedelta(minutes=15)
"""How long a fresh sign-in authorizes sensitive actions."""


@dataclass(frozen=True, slots=True)
class HumanIdentity:
    """A verified person: object id within a directory, and the sign-in session.

    Internal only. Never serialized, logged or returned; the repr hides it.

    Attributes:
        oid (UUID): The token's ``oid``.
        tid (UUID): The token's ``tid`` (the directory).
        sid (str): The token's ``sid`` (the identity provider's sign-in session).
    """

    oid: UUID = field(repr=False)
    tid: UUID = field(repr=False)
    sid: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ServiceIdentity:
    """Service work: a named job, never a fabricated person.

    Attributes:
        job (str): The job type; job types arrive with the worker (SPA-05).
    """

    job: str


@dataclass(frozen=True, slots=True)
class EngagementScope:
    """An auditor's engagement.

    Attributes:
        id (UUID): Engagement id.
        period_start (date): First business date in scope.
        period_end (date): Last business date in scope.
        record_classes (frozenset[RecordClass]): Classes in scope.
    """

    id: UUID
    period_start: date
    period_end: date
    record_classes: frozenset[RecordClass]


@dataclass(frozen=True, slots=True)
class Principal:
    """The verified caller within one tenant (contract 4, refined by R19).

    Attributes:
        identity (HumanIdentity | ServiceIdentity): Who is acting. Hidden from repr.
        subject_pseudonym (str): Keyed pseudonym, safe for audit and logs.
        tenant_id (UUID): The selected tenant.
        roles (frozenset[Role]): Live roles in that tenant.
        engagement (EngagementScope | None): Set for auditors only.
        auth_time (datetime | None): Access-token ``auth_time``; None while A9 is open.
        step_up_at (datetime | None): The session's latest verified fresh sign-in.
    """

    identity: HumanIdentity | ServiceIdentity = field(repr=False)
    subject_pseudonym: str
    tenant_id: UUID
    roles: frozenset[Role]
    engagement: EngagementScope | None = None
    auth_time: datetime | None = None
    step_up_at: datetime | None = None

    @property
    def permissions(self) -> frozenset[Permission]:
        """The union of the roles' permissions.

        Returns:
            frozenset[Permission]: Everything this principal may do.
        """
        return frozenset().union(*(MATRIX[role] for role in self.roles))


def require(principal: Principal, permission: Permission) -> None:
    """Refuse unless the principal holds the permission.

    Args:
        principal (Principal): The caller.
        permission (Permission): What the use case is about to do.

    Raises:
        ForbiddenError: If no role grants it.
    """
    if permission not in principal.permissions:
        raise ForbiddenError(f"missing permission {permission.value}")


def require_fresh(principal: Principal, now: datetime) -> None:
    """Refuse unless the principal signed in freshly within :data:`FRESH_FOR`.

    Only the server-recorded step-up counts while access-token ``auth_time`` is off.

    Args:
        principal (Principal): The caller.
        now (datetime): The database clock, read in the same transaction.

    Raises:
        StepUpRequiredError: If there is no fresh sign-in, or it's too old.
    """
    fresh = principal.step_up_at
    if fresh is None or not (now - FRESH_FOR <= fresh <= now + timedelta(seconds=60)):
        raise StepUpRequiredError("fresh sign-in required")
