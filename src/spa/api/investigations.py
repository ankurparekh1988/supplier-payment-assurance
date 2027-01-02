"""Investigation requests, state and the requester's draft for a case.

``POST`` needs ``investigation.request`` (assurance analysts and compliance reviewers) and
the case visible to the person; it carries an ``Idempotency-Key``, so a retry, however
late, replays the case's current state and never starts a run. It answers 202: the
investigation is queued, never done. While one is queued or running it is 409. ``GET``
needs ``case.read`` and returns the state; the draft itself goes only to the person who
requested it. Neither ever reports a case as investigated: a draft is not a decision, and
without an agent composed a run ends ``INCOMPLETE(agent_not_available)``.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from spa.api.auth import _REFUSALS, PROBLEM, Problem, TenantHeader, Token
from spa.app.errors import ServiceUnavailableError
from spa.app.investigations import Content, InvestigationService, InvestigationView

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


class DraftRule(BaseModel):
    """The procedure clause a rule claim cites, as the rulebook states it."""

    corpus: Literal["synthetic", "published"]
    label: str
    publisher: str
    title: str
    clause_id: str
    heading: str
    text: str
    version_label: str
    effective_from: str
    effective_to: str | None
    licence: str
    licence_url: str | None
    attribution: str


class DraftClaim(BaseModel):
    """One checked claim: the server's sentence and what it links to."""

    id: str
    predicate: str
    stance: Literal["supports", "challenges", "context"]
    target: Literal["case", "flag", "members", "rule"]
    sentence: str
    payments: list[UUID]
    rule: DraftRule | None = Field(default=None, exclude_if=lambda rule: rule is None)
    """For a ``rule`` claim: the clause, from the sealed row. Other claims omit it."""


class DraftReason(BaseModel):
    """One reasoning sentence and the claims it rests on."""

    code: str
    sentence: str
    claims: list[str]


class DraftItem(BaseModel):
    """Something missing, or a next step: about a payment, a flag's pair or the case."""

    code: str
    label: str
    payment: UUID | None
    payments: list[UUID] = []
    """The payments its subject stands for: one payment, a flag's two, or none."""


class DraftLimitation(BaseModel):
    """A limitation of the draft."""

    code: str
    label: str


class DraftResponse(BaseModel):
    """An AI-generated draft: server-written sentences over checked claims, no decision."""

    model_config = ConfigDict(from_attributes=True)

    assessment: Literal["possible_duplicate", "likely_legitimate", "undetermined"]
    claims: list[DraftClaim]
    reasoning: list[DraftReason]
    missing: list[DraftItem]
    next_steps: list[DraftItem]
    limitations: list[DraftLimitation]
    model: str
    prompt_version: str
    generated_at: datetime
    revision_no: int


class InvestigationReadResponse(InvestigationResponse):
    """The state, plus a drafted run's draft or why it is withheld.

    ``content`` is ``permission_required`` for a reader who may not request
    investigations, and ``out_of_date`` (with ``current`` false) once the case has changed
    since the draft. ``requested_by_you`` says whether the reader asked; never who did.
    """

    content: Content | None
    current: bool | None
    draft: DraftResponse | None
    requested_at: datetime | None
    requested_by_you: bool | None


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
    ) -> InvestigationReadResponse:
        """The case's investigation state, and the draft for its requester.

        Args:
            case_id (UUID): The case.
            service (InvestigationService): The investigation use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            InvestigationReadResponse: State, run number, safe reason code and draft.
        """
        view = await service.read(token, tenant, case_id)
        return InvestigationReadResponse(
            **_response(view).model_dump(),
            content=view.content,
            current=view.current,
            draft=DraftResponse.model_validate(view.draft) if view.draft else None,
            requested_at=view.requested_at,
            requested_by_you=view.requested_by_you,
        )

    return router
