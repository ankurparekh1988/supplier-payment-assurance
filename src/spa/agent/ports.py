"""What the agent may read, and the scopes and refusals its reads are bound by.

Both scopes are captured once by trusted code and checked again on every read: the
model never supplies a tenant, case, revision or right. A :class:`RunBinding` belongs
to one running investigation; a :class:`QualificationScope` is a short read-only check
with no run, and the tool guard refuses it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

OPEN_STATUSES = frozenset({"REVIEW_REQUIRED", "INCOMPLETE"})
"""Case statuses an agent may read; any other is ``case_closed``."""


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
    revision_no: int
    build_id: UUID
    build_generation: int
    restricted_class: str
    perm_screening: bool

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


Scope = RunBinding | QualificationScope
"""Either scope: the fields every read is checked against."""


@dataclass(frozen=True, slots=True)
class Rows:
    """Rows released by one read, with the case status checked in the same transaction.

    Attributes:
        rows (tuple[Mapping[str, object], ...]): At most the read's cap, in template order.
        status (str): The case status checked before the rows were read.
    """

    rows: tuple[Mapping[str, object], ...]
    status: str
