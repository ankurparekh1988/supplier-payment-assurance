"""Admin recovery routes for background work: replay a dead task, fail a stuck one.

Both need ``outbox.recover`` (admin, with a fresh sign-in). The body states the
generation (and, for fail, the failure count and lease generation) the admin is acting
on, so a repeated or stale request gets 409 instead of acting twice. Each response
returns the current values to quote next time. Another tenant's task is 404. Counts
are strict JSON integers: ``true`` or ``"1"`` is an invalid request.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from spa.api.auth import _REFUSALS, PROBLEM, Problem, TenantHeader, Token
from spa.app.errors import ServiceUnavailableError
from spa.app.ops import Recovered, RecoveryService

_REASON = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$", description="A lower-case reason code.")
_COUNT = Field(strict=True, ge=0, le=2**31 - 1)
# 2**53 - 1: exact in JSON, and far beyond any real lease generation.
_GENERATION = Field(strict=True, ge=0, le=2**53 - 1)


class ReplayRequest(BaseModel):
    """Replay the generation the admin saw."""

    expected_replay_count: int = _COUNT
    reason: str = _REASON


class FailRequest(BaseModel):
    """Record one failure at the counts the admin saw."""

    expected_replay_count: int = _COUNT
    expected_failure_count: int = _COUNT
    expected_lease_gen: int = _GENERATION
    reason: str = _REASON


class OutboxTaskView(BaseModel):
    """The task after the action: state and counters only."""

    id: UUID
    event_type: str
    status: str
    replay_count: int
    failure_count: int
    lease_gen: int


def recovery_service(request: Request) -> RecoveryService:
    """The configured recovery service, or 503.

    Args:
        request (Request): The request; its app holds the service.

    Returns:
        RecoveryService: The service.

    Raises:
        ServiceUnavailableError: If sign-in (and so recovery) isn't configured.
    """
    service: RecoveryService | None = getattr(request.app.state, "recovery", None)
    if service is None:
        raise ServiceUnavailableError("recovery is not configured")
    return service


Recovery = Annotated[RecoveryService, Depends(recovery_service)]

_CONFLICT: dict[int | str, dict[str, object]] = {
    409: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "conflict: the task is not in the expected state or generation",
    }
}


def _view(result: Recovered) -> OutboxTaskView:
    return OutboxTaskView(
        id=result.envelope.outbox_id,
        event_type=result.envelope.event_type,
        status=result.after,
        replay_count=result.envelope.replay_count,
        failure_count=result.failure_count,
        lease_gen=result.lease_gen,
    )


def outbox_router() -> APIRouter:
    """Build the recovery routes.

    Returns:
        APIRouter: Routes under ``/api/v1/outbox``.
    """
    router = APIRouter(
        prefix="/api/v1/outbox", tags=["operations"], responses={**_REFUSALS, **_CONFLICT}
    )

    @router.post("/{outbox_id}/replay")
    async def replay(
        outbox_id: UUID,
        body: ReplayRequest,
        service: Recovery,
        token: Token,
        tenant: TenantHeader = None,
    ) -> OutboxTaskView:
        """Replay a DEAD or POISONED task as a new generation.

        Args:
            outbox_id (UUID): The task.
            body (ReplayRequest): The expected generation and a reason code.
            service (RecoveryService): The recovery use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            OutboxTaskView: The task, now PENDING.
        """
        result = await service.replay(
            token, tenant, outbox_id, body.expected_replay_count, body.reason
        )
        return _view(result)

    @router.post("/{outbox_id}/fail")
    async def fail(
        outbox_id: UUID,
        body: FailRequest,
        service: Recovery,
        token: Token,
        tenant: TenantHeader = None,
    ) -> OutboxTaskView:
        """Record one failure on a stuck task no worker holds; at five it goes DEAD.

        Args:
            outbox_id (UUID): The task.
            body (FailRequest): The expected counts, lease generation and a reason.
            service (RecoveryService): The recovery use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            OutboxTaskView: The task after the failure.
        """
        result = await service.fail(
            token,
            tenant,
            outbox_id,
            body.expected_replay_count,
            body.expected_failure_count,
            body.expected_lease_gen,
            body.reason,
        )
        return _view(result)

    return router
