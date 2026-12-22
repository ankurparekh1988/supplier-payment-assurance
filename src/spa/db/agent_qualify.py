"""The qualification scope: the agent's read path on a finished AC8-shaped investigation.

Only ``spa.jobs`` may import this (an import-linter contract), so no production path can
bind through it. It shares every check of a binding (admission, the requester's locked
live rights, the one-statement head and current-build check, whole-case provenance) but
requires a terminal ``INCOMPLETE(agent_not_available)`` investigation where a binding
requires a running run, and it carries its own short deadline and no run or ledger state.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from spa.agent.ports import AgentRefusal, QualificationScope
from spa.agent.seal import SEAL
from spa.app.investigations import Investigation
from spa.db.agent_session import Clock, bind_subject
from spa.domain.states import InvestigationState

QUALIFY_SECONDS = 30
NOT_AVAILABLE = "agent_not_available"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _terminal(row: Investigation) -> AgentRefusal | None:
    if (row.state, row.reason_code, row.in_flight) != (
        InvestigationState.INCOMPLETE, NOT_AVAILABLE, False,
    ):  # fmt: skip
        return AgentRefusal.RUN_NOT_STARTED
    return None


async def qualify(
    engine: AsyncEngine,
    tenant_id: UUID,
    investigation_id: UUID,
    requester: tuple[UUID, UUID],
    *,
    clock: Clock = _utcnow,
) -> QualificationScope | AgentRefusal:
    """Scope a read to a terminal ``INCOMPLETE(agent_not_available)`` investigation's case.

    Args:
        engine (AsyncEngine): From :func:`spa.db.agent_session.agent_engine`.
        tenant_id (UUID): The tenant the job checks.
        investigation_id (UUID): The investigation.
        requester (tuple[UUID, UUID]): Its requester's directory and object id, as the job
            found them; checked again against the share-locked row.
        clock (Clock): The time the deadline is set and measured with.

    Returns:
        QualificationScope | AgentRefusal: The scope, ``run_not_owned`` for another
        requester or no such investigation, ``run_not_started`` for any other state, or
        the binding check that failed.
    """
    deadline = clock() + timedelta(seconds=QUALIFY_SECONDS)
    found = await bind_subject(
        engine, tenant_id, investigation_id, requester, deadline, _terminal, clock=clock
    )
    if isinstance(found, AgentRefusal):
        return found
    row, head, perm_screening = found
    return QualificationScope(
        tenant_id=tenant_id,
        requester_directory=row.requester_directory,
        requester_oid=row.requester_oid,
        case_id=row.case_id,
        status=head.status,
        revision_no=head.revision_no,
        build_id=head.build_id,
        build_generation=head.build_generation,
        restricted_class=head.restricted_class,
        perm_screening=perm_screening,
        deadline=deadline,
        seal=SEAL,
    )
