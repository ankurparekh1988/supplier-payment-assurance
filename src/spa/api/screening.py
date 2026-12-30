"""Screening cases: the compliance queue, one case's evidence, and a reviewer's decision.

Reads need ``screening.read`` and a decision ``screening.decide`` with a fresh sign-in;
only the compliance reviewer has them. A decision is Confirmed or False positive with a
comment on the version the person saw; it never changes a screening result. A decision
carries an ``Idempotency-Key``: a retry of the same request returns the first result,
the same key for anything else is 409. Another tenant's case is 404.

Payments are exact strings, never JSON numbers, and count only current payments on or
after the entry's Date Designated: earlier payments and undated entries are unknowns.
"""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field

from spa.api.auth import _REFUSALS, PROBLEM, Problem, TenantHeader, Token
from spa.app.errors import ServiceUnavailableError
from spa.app.screening_cases import (
    COMMENT_MAX,
    OFFSET_MAX,
    PAGE_MAX,
    DecisionRecord,
    HitRecord,
    ScreeningCaseRow,
    ScreeningCaseService,
    ScreeningDecision,
)

Status = Literal["OPEN", "CONFIRMED", "FALSE_POSITIVE"]
Subject = Literal["SUPPLIER", "OFFICER", "PSC"]


def _service(request: Request) -> ScreeningCaseService:
    service: ScreeningCaseService | None = getattr(request.app.state, "screening", None)
    if service is None:
        raise ServiceUnavailableError("screening review is not configured")
    return service


Screening = Annotated[ScreeningCaseService, Depends(_service)]


class ScreeningCaseView(BaseModel):
    """A screening case as its head hit shows it."""

    id: UUID
    supplier_id: UUID
    supplier: str | None
    subject_kind: Subject
    subject_form: str
    unique_id: str
    entry_kind: Literal["INDIVIDUAL", "ENTITY", "SHIP"]
    regime: str
    result: Literal["STRONG", "POSSIBLE"]
    score: str
    status: Status
    version: int
    opened_at: datetime


class ScreeningCasePageView(BaseModel):
    """A page of cases, Strong first, then by score; ``total`` counts the filter."""

    items: list[ScreeningCaseView]
    total: int


class AgreedView(BaseModel):
    """An identifier that agreed, as compared."""

    kind: str
    value: str


class HitView(BaseModel):
    """One hit: what matched, what agreed, and the list snapshot it came from."""

    id: UUID
    result: Literal["STRONG", "POSSIBLE"]
    score: str
    subject_kind: Subject
    subject_form: str
    matched_form: str
    agreed: list[AgreedView]
    relationship: str | None
    control_band: list[str]
    source_date: date | None
    entry_kind: str
    regime: str
    designated_on: date | None
    list_generated_on: date
    load_sequence: int
    screened_at: datetime


class ScreeningDecisionView(BaseModel):
    """A recorded decision (who decided stays in the restricted row)."""

    id: UUID
    decision: ScreeningDecision
    comment: str
    case_version: int
    hit_id: UUID
    actor_role: str
    decided_at: datetime


class CheckView(BaseModel):
    """A check in the supplier's latest screening result."""

    check: Literal["DIRECT", "IDENTITY", "RELATED"]
    state: Literal["COMPLETE", "NOT_SCREENED", "NOT_APPLICABLE"]
    reason: str | None


class PaidView(BaseModel):
    """Current payments on or after the designation; null when the entry is undated."""

    payments: int
    total: str = Field(pattern=r"^-?[0-9]{1,17}\.[0-9]{2}$")
    since: date


class ScreeningCaseDetailView(BaseModel):
    """A case with its head hit, the latest 20 hits and decisions, payments and checks."""

    case: ScreeningCaseView
    head: HitView
    hits: list[HitView]
    hits_total: int
    decisions: list[ScreeningDecisionView]
    decisions_total: int
    paid_while_matched: PaidView | None
    supplier_result: str | None
    checks: list[CheckView]


class ScreeningDecisionRequest(BaseModel):
    """The decision and comment, on the version the person saw."""

    decision: ScreeningDecision
    comment: str = Field(min_length=1, max_length=COMMENT_MAX)
    expected_version: int = Field(strict=True, ge=1, le=2**31 - 1)


class ScreeningDecisionResponse(BaseModel):
    """The decision and the case after it; ``replayed`` for a repeated request."""

    decision: ScreeningDecisionView
    case: ScreeningCaseView
    replayed: bool


_CONFLICT: dict[int | str, dict[str, object]] = {
    409: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "conflict_version, not_decidable or idempotency_conflict",
    },
    422: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "invalid_request",
    },
}


def _case(r: ScreeningCaseRow) -> ScreeningCaseView:
    return ScreeningCaseView(
        id=r.id, supplier_id=r.supplier_id, supplier=r.supplier, subject_kind=r.subject_kind,
        subject_form=r.subject_form, unique_id=r.unique_id, entry_kind=r.entry_kind,
        regime=r.regime, result=r.result, score=r.score, status=r.status, version=r.version,
        opened_at=r.opened_at,
    )  # fmt: skip


def _hit(h: HitRecord) -> HitView:
    return HitView(
        id=h.id, result=h.result, score=h.score, subject_kind=h.subject_kind,
        subject_form=h.subject_form, matched_form=h.matched_form,
        agreed=[AgreedView(kind=k, value=v) for k, v in h.agreed],
        relationship=h.relationship, control_band=list(h.control_band),
        source_date=h.source_date, entry_kind=h.entry_kind, regime=h.regime,
        designated_on=h.designated_on, list_generated_on=h.generated_on,
        load_sequence=h.load_sequence, screened_at=h.screened_at,
    )  # fmt: skip


def _decision(d: DecisionRecord) -> ScreeningDecisionView:
    return ScreeningDecisionView(
        id=d.id, decision=ScreeningDecision(d.decision), comment=d.comment,
        case_version=d.case_version, hit_id=d.hit_id, actor_role=d.actor_role,
        decided_at=d.decided_at,
    )  # fmt: skip


def screening_router() -> APIRouter:
    """Build the screening case routes.

    Returns:
        APIRouter: Routes under ``/api/v1/cases/screening``.
    """
    router = APIRouter(
        prefix="/api/v1/cases/screening", tags=["screening"], responses={**_REFUSALS}
    )

    @router.get("", responses=_CONFLICT)
    async def list_cases(
        service: Screening,
        token: Token,
        tenant: TenantHeader = None,
        status: Annotated[list[Status] | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 50,
        offset: Annotated[int, Query(ge=0, le=OFFSET_MAX)] = 0,
    ) -> ScreeningCasePageView:
        """Return a page of screening cases, Strong first, then by score.

        Args:
            service (ScreeningCaseService): The screening review use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (list[str] | None): Statuses; OPEN by default.
            limit (int): 1 to 100.
            offset (int): Cases to skip.

        Returns:
            ScreeningCasePageView: The page.
        """
        page = await service.list_cases(token, tenant, status, limit, offset)
        return ScreeningCasePageView(items=[_case(r) for r in page.items], total=page.total)

    @router.get("/{case_id}")
    async def detail(
        case_id: UUID, service: Screening, token: Token, tenant: TenantHeader = None
    ) -> ScreeningCaseDetailView:
        """Return one screening case with its evidence and history.

        Args:
            case_id (UUID): The case.
            service (ScreeningCaseService): The screening review use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            ScreeningCaseDetailView: The case.
        """
        d = await service.detail(token, tenant, case_id)
        paid = None
        if d.paid_payments is not None and d.head.designated_on is not None:
            paid = PaidView(
                payments=d.paid_payments, total=f"{d.paid_total:.2f}", since=d.head.designated_on
            )
        return ScreeningCaseDetailView(
            case=_case(d.case), head=_hit(d.head), hits=[_hit(h) for h in d.hits],
            hits_total=d.hits_total, decisions=[_decision(x) for x in d.decisions],
            decisions_total=d.decisions_total, paid_while_matched=paid,
            supplier_result=d.supplier_result,
            checks=[CheckView(check=c.check, state=c.state, reason=c.reason) for c in d.checks],
        )  # fmt: skip

    @router.post("/{case_id}/decisions", responses=_CONFLICT)
    async def decide(
        case_id: UUID,
        body: ScreeningDecisionRequest,
        service: Screening,
        token: Token,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        tenant: TenantHeader = None,
    ) -> ScreeningDecisionResponse:
        """Record a compliance decision on the version the person saw.

        Args:
            case_id (UUID): The case.
            body (ScreeningDecisionRequest): Decision, comment and quoted version.
            service (ScreeningCaseService): The screening review use cases.
            token (str): The bearer access token.
            idempotency_key (UUID): The ``Idempotency-Key`` header.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            ScreeningDecisionResponse: The decision and the case after it.
        """
        r = await service.decide(
            token, tenant, case_id, body.decision, body.comment, body.expected_version,
            idempotency_key,
        )  # fmt: skip
        return ScreeningDecisionResponse(
            decision=_decision(r.decision), case=_case(r.case), replayed=r.replayed
        )

    return router
