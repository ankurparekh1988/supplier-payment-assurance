"""What the agent may read, and the scopes and refusals its reads are bound by.

Both scopes are captured once by trusted code and checked again on every read: the
model never supplies a tenant, case, revision or right. A :class:`RunBinding` belongs
to one running investigation; a :class:`QualificationScope` is a short read-only check
with no run, and the tool guard refuses it.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID

from spa.agent.seal import SEAL
from spa.domain.facts import OPEN_STATUSES as OPEN_STATUSES

if TYPE_CHECKING:  # the ledger and task types import this module
    from spa.app.spend_runs import Takeover
    from spa.app.tasks import Task

SYNTHETIC = "SYNTHETIC"
"""Generated, labelled test data."""
PUBLISHED = "PUBLISHED"
"""Council data published under a recorded open licence (``docs/data-sources.md``)."""
ELIGIBLE: Final = frozenset({SYNTHETIC, PUBLISHED})
"""The classes the agent may read (D1-A): a case wholly of one, never ``MIXED`` or ``UNKNOWN``."""
TEXT_SENT: Final = frozenset({SYNTHETIC})
"""The classes whose supplier text may be screened and sent. A licence says nothing about
what a published text field holds, so a published name leaves only as its per-run ref."""


def utcnow() -> datetime:
    """The default clock for agent deadlines."""
    return datetime.now(UTC)


class AgentRefusal(StrEnum):
    """Why an agent read was refused. Codes only: never arguments, refs or values."""

    ACTOR_REVOKED = "actor_revoked"
    RUN_NOT_OWNED = "run_not_owned"
    RUN_NOT_STARTED = "run_not_started"
    RUN_DEADLINE = "run_deadline"
    CASE_NOT_VISIBLE = "case_not_visible"
    CASE_CLOSED = "case_closed"
    CASE_CHANGED = "case_changed"
    EVIDENCE_NOT_CURRENT = "evidence_not_current"
    PROVENANCE = "provenance"
    CLASS_MISMATCH = "class_mismatch"
    TOOL_FAILED = "tool_failed"
    TOOL_UNKNOWN = "tool_unknown"
    ARGS_INVALID = "args_invalid"
    TOOL_LIMIT = "tool_limit"
    OUT_OF_SCOPE = "out_of_scope"
    ROW_LIMIT = "row_limit"
    BYTE_LIMIT = "byte_limit"
    UNTRUSTED_LIMIT = "untrusted_limit"


@dataclass(frozen=True, slots=True)
class RunBinding:
    """One running investigation's read scope, checked at runner start.

    Attributes:
        tenant_id (UUID): The task's tenant.
        requester_directory (UUID): The requester's directory (``tid``).
        requester_oid (UUID): The requester's object id.
        investigation_id (UUID): The investigation.
        run_no (int): Its run number.
        attempt (int): Its attempt.
        run_id (UUID): The ledger run id, derived from the locked row.
        outbox_id (UUID): The selected outbox task.
        lease_gen (int): The runner's own lease generation.
        ledger_generation (int): The ledger run's generation at takeover.
        dispatch_deadline (datetime): The run's original deadline; never restarted.
        case_id (UUID): The case.
        status (str): The case status checked at binding, the only one the model sees.
        case_version (int): The case header's version, read with the status: any
            decision, final or not, advances it.
        revision_no (int): The head revision checked at binding.
        build_id (UUID): The current build holding that revision.
        build_generation (int): That build's generation.
        restricted_class (str): The case's class; every row must carry it.
        perm_screening (bool): Whether SCREENING rows may be read (derived, §7.4).
    """

    tenant_id: UUID
    requester_directory: UUID
    requester_oid: UUID
    investigation_id: UUID
    run_no: int
    attempt: int
    run_id: UUID
    outbox_id: UUID
    lease_gen: int
    ledger_generation: int
    dispatch_deadline: datetime
    case_id: UUID
    status: str
    case_version: int
    revision_no: int
    build_id: UUID
    build_generation: int
    restricted_class: str
    perm_screening: bool
    seal: object = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        """Refuse a scope built anywhere but the binding code.

        Raises:
            TypeError: Without the binding code's seal.
        """
        if self.seal is not SEAL:
            raise TypeError("a scope is built only by the binding code")

    @property
    def deadline(self) -> datetime:
        """The time by which every read must finish: the run's own deadline."""
        return self.dispatch_deadline


@dataclass(frozen=True, slots=True)
class QualificationScope:
    """A read-only scope for the hosted qualification check: the case, no run.

    Attributes:
        tenant_id (UUID): The tenant.
        requester_directory (UUID): The requester's directory (``tid``).
        requester_oid (UUID): The requester's object id.
        case_id (UUID): The case.
        status (str): The case status checked when the scope was made.
        revision_no (int): The head revision checked then.
        build_id (UUID): The current build holding that revision.
        build_generation (int): That build's generation.
        restricted_class (str): The case's class.
        perm_screening (bool): Whether SCREENING rows may be read.
        deadline (datetime): When the check must have finished.
    """

    tenant_id: UUID
    requester_directory: UUID
    requester_oid: UUID
    case_id: UUID
    status: str
    revision_no: int
    build_id: UUID
    build_generation: int
    restricted_class: str
    perm_screening: bool
    deadline: datetime
    seal: object = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        """Refuse a scope built anywhere but the binding code.

        Raises:
            TypeError: Without the binding code's seal.
        """
        if self.seal is not SEAL:
            raise TypeError("a scope is built only by the binding code")


Scope = RunBinding | QualificationScope
"""Either scope: the fields every read is checked against."""


@dataclass(frozen=True, slots=True)
class Rows:
    """Rows released by one read, with the case status checked in the same transaction.

    Attributes:
        rows (tuple[Mapping[str, object], ...]): At most the read's cap, in template order.
        status (str): The case status checked before the rows were read.
        provenance (str): The whole pinned case's provenance, read in the same transaction.
    """

    rows: tuple[Mapping[str, object], ...]
    status: str
    provenance: str


@dataclass(frozen=True, slots=True)
class RunningRun:
    """The ledger's running run, as the run authority reports it.

    Attributes:
        generation (int): The ledger run row's generation.
        dispatch_deadline (datetime): Set once at the STARTED takeover, never restarted.
    """

    generation: int
    dispatch_deadline: datetime


class RunAuthority(Protocol):
    """The ledger's word on whether a run is running for this delivery."""

    async def running(
        self, run_id: UUID, tenant_id: UUID, outbox_id: UUID, lease_gen: int
    ) -> RunningRun | AgentRefusal:
        """Return the running run bound to this tenant, outbox row and lease, or why not.

        Args:
            run_id (UUID): The ledger run id.
            tenant_id (UUID): The task's tenant.
            outbox_id (UUID): The task's outbox row.
            lease_gen (int): The runner's own lease generation.

        Returns:
            RunningRun | AgentRefusal: The run, ``run_not_owned`` for another tenant,
            outbox row or lease, or ``run_not_started`` when it isn't running.
        """
        ...


class AgentReads(Protocol):
    """The agent's only way to read: bind a run once, then read within it."""

    async def bind_run(
        self, task: "Task", rid: UUID, lease_gen: int, takeover: "Takeover"
    ) -> RunBinding | AgentRefusal:
        """Bind a started run to its investigation, case and requester, or refuse."""
        ...

    async def recheck(self, binding: RunBinding) -> AgentRefusal | None:
        """Check the binding again before a protected use; None if it still holds."""
        ...

    async def read(
        self, scope: Scope, template: str | None, args: Mapping[str, Any], cap: int
    ) -> Rows | AgentRefusal:
        """Run one fixed template, by name, within the scope, or refuse."""
        ...
