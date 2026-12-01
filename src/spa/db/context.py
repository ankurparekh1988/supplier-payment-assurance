"""Transaction-local security context: the ``app.*`` settings that RLS policies read.

Trusted code sets these once per transaction, from a validated principal (SPA-04).
Every call writes **every** key, blanking the ones it doesn't use, so nothing from an
earlier context can survive. Values are bound parameters and keys are a fixed list,
never taken from a request. Settings are transaction-local (``is_local``), so they end
with the transaction whether it commits, rolls back or fails.

This is a cooperative boundary: code holding a connection could set other values. The
database doesn't verify tokens; the unit of work does (architecture 6.2).
"""

import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

KEYS: Final = (
    "app.tenant_id",
    "app.auth_mode",
    "app.perm_screening",
    "app.engagement_id",
    "app.eng_from",
    "app.eng_to",
    "app.eng_classes",
    "app.auth_oid",
    "app.auth_tid",
)
"""Every setting the policies and the bootstrap function read."""

# Same rule as the engagement table's CHECK: classes travel comma-joined.
_RECORD_CLASS = re.compile(r"[a-z][a-z0-9_]*")


class AuthMode(StrEnum):
    """How a tenant-scoped transaction is authorized (architecture 5.5)."""

    MEMBER = "member"
    AUDITOR = "auditor"
    SERVICE = "service"


@dataclass(frozen=True, slots=True)
class Engagement:
    """An auditor's engagement: the period and record classes it may read.

    Attributes:
        id (UUID): Engagement id.
        period_start (date): First business date in scope.
        period_end (date): Last business date in scope.
        record_classes (frozenset[str]): Record classes in scope, e.g. ``payment``.
    """

    id: UUID
    period_start: date
    period_end: date
    record_classes: frozenset[str]

    def __post_init__(self) -> None:
        """Reject an engagement the policies would read wrongly.

        Raises:
            ValueError: If the period is reversed, or a class is empty or contains a
                comma (classes are passed comma-joined).
        """
        if self.period_start > self.period_end:
            raise ValueError("engagement period is reversed")
        if not self.record_classes or not all(
            _RECORD_CLASS.fullmatch(c) for c in self.record_classes
        ):
            raise ValueError("engagement record classes must be lower-case identifiers")


@dataclass(frozen=True, slots=True)
class IdentityContext:
    """Bootstrap context: only the verified token subject, before a tenant is chosen.

    Only the ``auth`` functions read these; with no tenant selected, no tenant row is
    visible.

    Attributes:
        subject_oid (UUID): The token's ``oid``.
        directory_tid (UUID): The token's ``tid``.
    """

    subject_oid: UUID
    directory_tid: UUID


@dataclass(frozen=True, slots=True)
class TenantContext:
    """A tenant-scoped context, chosen from one of the principal's memberships.

    Attributes:
        tenant_id (UUID): The selected tenant.
        auth_mode (AuthMode): Member, auditor or service.
        perm_screening (bool): Whether SCREENING rows may be read.
        engagement (Engagement | None): Required for auditors, forbidden otherwise.
        subject (IdentityContext | None): The verified person acting, so the membership
            lock can bind subject and tenant together. Never set for service work.
    """

    tenant_id: UUID
    auth_mode: AuthMode
    perm_screening: bool = False
    engagement: Engagement | None = None
    subject: IdentityContext | None = None

    def __post_init__(self) -> None:
        """Refuse an engagement that doesn't match the mode, or a person on service work.

        Raises:
            ValueError: If the engagement doesn't match the mode, or service work
                carries a subject.
        """
        if (self.auth_mode is AuthMode.AUDITOR) != (self.engagement is not None):
            raise ValueError("an engagement is required for auditors and only for auditors")
        if self.auth_mode is AuthMode.SERVICE and self.subject is not None:
            raise ValueError("service work has no human subject")


def settings_for(context: IdentityContext | TenantContext) -> dict[str, str]:
    """Return the value of every key for a context; unused keys are empty.

    Args:
        context (IdentityContext | TenantContext): The context to apply.

    Returns:
        dict[str, str]: A value for every key in :data:`KEYS`.
    """
    values = dict.fromkeys(KEYS, "")
    if isinstance(context, IdentityContext):
        values["app.auth_oid"] = str(context.subject_oid)
        values["app.auth_tid"] = str(context.directory_tid)
        return values
    values["app.tenant_id"] = str(context.tenant_id)
    values["app.auth_mode"] = context.auth_mode.value
    values["app.perm_screening"] = "on" if context.perm_screening else "off"
    if context.subject is not None:
        values["app.auth_oid"] = str(context.subject.subject_oid)
        values["app.auth_tid"] = str(context.subject.directory_tid)
    if context.engagement is not None:
        values["app.engagement_id"] = str(context.engagement.id)
        values["app.eng_from"] = context.engagement.period_start.isoformat()
        values["app.eng_to"] = context.engagement.period_end.isoformat()
        values["app.eng_classes"] = ",".join(sorted(context.engagement.record_classes))
    return values


_APPLY = text("SELECT " + ", ".join(f"set_config(:k{i}, :v{i}, true)" for i in range(len(KEYS))))


async def apply(connection: AsyncConnection, context: IdentityContext | TenantContext) -> None:
    """Set every ``app.*`` key for the current transaction.

    Args:
        connection (AsyncConnection): A connection inside a transaction this caller owns.
        context (IdentityContext | TenantContext): The context to apply.

    Raises:
        RuntimeError: If no transaction is active; a setting made outside one would
            be lost at once, or worse, outlive the request on a pooled connection.
    """
    if not connection.in_transaction():
        raise RuntimeError("security context must be applied inside a transaction")
    values = settings_for(context)
    params: dict[str, str] = {}
    for i, key in enumerate(KEYS):
        params[f"k{i}"] = key
        params[f"v{i}"] = values[key]
    await connection.execute(_APPLY, params)
