"""Investigation requests and state for a case (SPA-39; the agent itself is SPA-24).

``POST`` needs ``investigation.request`` (assurance analysts and compliance reviewers) and
the case visible to the person; it carries an ``Idempotency-Key``, so a retry, however
late, replays the case's current state and never starts a run. It answers 202: the
investigation is queued, never done. While one is queued or running it is 409. ``GET``
needs ``case.read``. Neither ever reports a case as investigated: until the agent
exists, a run ends ``INCOMPLETE(agent_not_available)``.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel

from spa.api.auth import _REFUSALS, PROBLEM, Problem, TenantHeader, Token
from spa.app.errors import ServiceUnavailableError
from spa.app.investigations import InvestigationService, InvestigationView

State = Literal[
    "NOT_REQUESTED", "QUEUED", "RUNNING", "DRAFTED", "INCOMPLETE", "FAILED", "DEFERRED_BUDGET",
    "DEFERRED_DISABLED",
]  # fmt: skip


class InvestigationResponse(BaseModel):
    """The case's investigation: state, run number and a safe reason code."""

    case_id: UUID
    state: State
    run_no: int
    reason_code: str | None
    replayed: bool


def investigation_service(request: Request) -> InvestigationService:
    """The configured investigation service, or 503.

    Args:
        request (Request): The request; its app holds the service.

    Returns:
        InvestigationService: The service.

    Raises:
        ServiceUnavailableError: If sign-in (and so investigations) isn't configured.
    """
    service: InvestigationService | None = getattr(request.app.state, "investigations", None)
    if service is None:
        raise ServiceUnavailableError("investigations are not configured")
    return service


Investigations = Annotated[InvestigationService, Depends(investigation_service)]
_CONFLICT: dict[int | str, dict[str, object]] = {
    409: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "conflict_version (queued or running) or idempotency_conflict",
    },
}


def _response(view: InvestigationView) -> InvestigationResponse:
    return InvestigationResponse(
        case_id=view.case_id,
        state=view.state,
        run_no=view.run_no,
        reason_code=view.reason_code,
        replayed=view.replayed,
    )


def investigations_router() -> APIRouter:
    """Build the investigation routes.

    Returns:
        APIRouter: Routes under ``/api/v1/cases/{case_id}/investigation``.
    """
    router = APIRouter(prefix="/api/v1/cases", tags=["investigations"], responses={**_REFUSALS})

    @router.post("/{case_id}/investigation", status_code=202, responses=_CONFLICT)
    async def request_investigation(
        case_id: UUID,
        service: Investigations,
        token: Token,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        tenant: TenantHeader = None,
    ) -> InvestigationResponse:
        """Queue an AI investigation of a visible case.

        Args:
            case_id (UUID): The case.
            service (InvestigationService): The investigation use cases.
            token (str): The bearer access token.
            idempotency_key (UUID): The ``Idempotency-Key`` header.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            InvestigationResponse: The investigation after the request.
        """
        return _response(await service.request(token, tenant, case_id, idempotency_key))

    @router.get("/{case_id}/investigation")
    async def read_investigation(
        case_id: UUID, service: Investigations, token: Token, tenant: TenantHeader = None
    ) -> InvestigationResponse:
        """The case's investigation state.

        Args:
            case_id (UUID): The case.
            service (InvestigationService): The investigation use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            InvestigationResponse: State, run number and safe reason code.
        """
        return _response(await service.read(token, tenant, case_id))

    return router
