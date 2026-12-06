"""The database roles and role memberships the schema relies on.

Roles are cluster-wide, so an administrator creates them (``spa.db.provision``) and
migrations only check them (``spa.db.preflight``). No role is a superuser or bypasses
row-level security; the attributes below are the complete allowed set.
"""

from dataclasses import dataclass

SCHEMAS = ("spa", "auth")
"""Application schemas, created by the administrator and owned by ``spa_migrator``."""


@dataclass(frozen=True, slots=True)
class Role:
    """A role and whether it may log in.

    Attributes:
        name (str): Role name.
        login (bool): True for a connecting identity, False for an object owner or a
            role that is only ever entered with ``SET ROLE``.
    """

    name: str
    login: bool


@dataclass(frozen=True, slots=True)
class Membership:
    """A role membership, granted with PostgreSQL 16's explicit options.

    Every membership is ``INHERIT FALSE`` and ``ADMIN FALSE``: the member gains nothing
    until it runs ``SET ROLE``, and can't grant the role onward.

    Attributes:
        role (str): The role being granted.
        member (str): The role receiving it.
    """

    role: str
    member: str


ROLES = (
    Role("spa_migrator", login=True),  # owns the schema; used only by migrations
    Role("spa_app", login=True),  # API request use cases
    Role("spa_worker", login=True),  # job use cases
    Role("spa_scanner", login=True),  # document scan job (grants arrive in SPA-28)
    Role("spa_dispatcher", login=True),  # outbox metadata only, across tenants
    Role("spa_auth_owner", login=False),  # owns auth.my_memberships()
    Role("spa_view_owner", login=False),  # owns agent views (SPA-23)
    Role("spa_agent_ro", login=False),  # agent tool reads, entered by the worker
    Role("spa_case_currency", login=False),  # owns spa.case_evidence_state()
)
ROLE_NAMES = frozenset(role.name for role in ROLES)
FUNCTION_OWNERS = ("spa_auth_owner", "spa_view_owner", "spa_case_currency")
"""NOLOGIN roles that may own functions handed over by the migrator."""

MEMBERSHIPS = (
    # The migrator transfers objects to the NOLOGIN owners, which needs SET ROLE.
    Membership("spa_auth_owner", "spa_migrator"),
    Membership("spa_view_owner", "spa_migrator"),
    Membership("spa_case_currency", "spa_migrator"),
    # The worker enters the agent's read-only role for tool calls (architecture 5.6).
    Membership("spa_agent_ro", "spa_worker"),
)
