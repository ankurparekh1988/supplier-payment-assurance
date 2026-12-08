"""The database roles and role memberships the schema relies on.

Roles are cluster-wide, so an administrator creates them (``spa.db.provision``) and
migrations only check them (``spa.db.preflight``). No role is a superuser. Only
``spa_checkpoint`` bypasses row-level security: it takes the full logical backup at the
close of a hosted window, reads only, and may log in only during that step.
"""

from dataclasses import dataclass

SCHEMAS = ("spa", "auth")
"""Application schemas, created by the administrator and owned by ``spa_migrator``."""


@dataclass(frozen=True, slots=True)
class Role:
    """A role, whether it may log in, and the one exception to row-level security.

    A login role may be fenced (NOLOGIN) at any time: the hosted window does that while
    it is closed. A NOLOGIN role may never log in.

    Attributes:
        name (str): Role name.
        login (bool): True for a connecting identity, False for an object owner or a
            role that is only ever entered with ``SET ROLE``.
        bypassrls (bool): Bypasses row-level security. Only the checkpoint role.
        fenced_at_rest (bool): Created NOLOGIN; logs in only while explicitly unfenced.
    """

    name: str
    login: bool
    bypassrls: bool = False
    fenced_at_rest: bool = False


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
    # Full logical backup at window close: reads every tenant, writes nothing.
    Role("spa_checkpoint", login=True, bypassrls=True, fenced_at_rest=True),
    Role("spa_window_owner", login=False),  # owns the window-state functions
)
ROLE_NAMES = frozenset(role.name for role in ROLES)
RUNTIME_LOGINS = ("spa_app", "spa_dispatcher", "spa_scanner", "spa_worker")
"""The window's runtime logins: fenced from creation in Azure, unfenced only by the window."""
FUNCTION_OWNERS = ("spa_auth_owner", "spa_view_owner", "spa_case_currency", "spa_window_owner")
"""NOLOGIN roles that may own functions handed over by the migrator."""

MEMBERSHIPS = (
    # The migrator transfers objects to the NOLOGIN owners, which needs SET ROLE.
    Membership("spa_auth_owner", "spa_migrator"),
    Membership("spa_view_owner", "spa_migrator"),
    Membership("spa_case_currency", "spa_migrator"),
    Membership("spa_window_owner", "spa_migrator"),
    # The worker enters the agent's read-only role for tool calls (architecture 5.6).
    Membership("spa_agent_ro", "spa_worker"),
)
