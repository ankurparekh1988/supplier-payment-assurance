"""Duplicate review cases: read them, and record a person's decision (FR-12, FR-18).

Reads need ``case.read`` and a decision ``case.decide`` with a fresh sign-in; auditors
get no case access yet. Amounts are exact strings, never JSON numbers: a case amount is
money (below £1 trillion), a potential exposure is bounded below 10**17. A potential
exposure is never a confirmed loss.

A decision quotes the version and revision the person saw and carries an
``Idempotency-Key``: a retry of the same request returns the first result, the same key
for anything else is 409. Another tenant's case is 404.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field

from spa.api.auth import _REFUSALS, PROBLEM, Problem, TenantHeader, Token
from spa.app.cases import (
    DETAIL_PAGE_MAX,
    OFFSET_MAX,
    PAGE_MAX,
    SEARCH_MAX,
    CaseDetail,
    CaseService,
    CaseSummary,
    DecisionResult,
)
from spa.app.errors import ServiceUnavailableError
from spa.domain.cases import Decision

MONEY = r"^[0-9]{1,12}\.[0-9]{2}$"
EXPOSURE = r"^-?[0-9]{1,17}\.[0-9]{2}$"
# A sum of payments, as the store returns it (numeric(19,2)): never negative.
AGGREGATE = r"^[0-9]{1,17}\.[0-9]{2}$"
LABEL = (
    "Potential exposure in current detection evidence, including decided cases. Not confirmed loss."
)
_VERSION = Field(strict=True, ge=1, le=2**31 - 1)

Status = Literal["REVIEW_REQUIRED", "INCOMPLETE", "SUPERSEDED", "CONFIRMED_BY_HUMAN",
                 "DISMISSED_BY_HUMAN"]  # fmt: skip


Provenance = Literal["PUBLISHED", "SYNTHETIC", "MIXED", "UNKNOWN"]
"""Where the records came from: a publisher, synthetic generation, both, or unverified."""


class SourceView(BaseModel):
    """A data source a case's payments came from."""

    code: str
    name: str


class CaseSummaryView(BaseModel):
    """A case: its state, its amount, its potential exposure and its data sources."""

    id: UUID
    family: Literal["SAME_SUPPLIER", "NEAR_ALIAS"]
    status: Status
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    amount: str = Field(pattern=MONEY)
    members: int
    potential_exposure: str = Field(pattern=EXPOSURE)
    evidence_current: bool
    incomplete_reasons: list[str]
    version: int
    revision_no: int
    sources: list[SourceView]
    suppliers: list[str]
    provenance: Provenance


class CasePageView(BaseModel):
    """A page of cases. A rebuild between pages may reorder later pages.

    Page by ``next_cursor``, or by ``offset`` for numbered pages, where ``total`` counts the
    cases matching the filters (null with a cursor, or for an empty page past the end).
    """

    items: list[CaseSummaryView]
    next_cursor: str | None
    generation: int | None
    total: int | None


class DecisionView(BaseModel):
    """A recorded decision (who decided is in the audit log, not here)."""

    id: UUID
    decision: str
    final: bool
    case_version: int
    revision_no: int
    actor_role: str
    decided_at: str


class CaseDetailView(BaseModel):
    """A case with bounded history: the latest 20 decisions and links, and the totals."""

    case: CaseSummaryView
    anchor_payment_id: UUID
    superseded_by: UUID | None
    origin_case_id: UUID | None
    decisions: list[DecisionView]
    decisions_total: int
    links: list[UUID]
    links_total: int


POST_DISSOLUTION_LABEL = (
    "Value of payments made after the supplier company's dissolution date, gross. It may "
    "overlap the duplicate figure and is never added to it."
)


class PostDissolutionView(BaseModel):
    """The second, separate figure: payments after dissolution in current anomaly runs.

    ``gross_value``, ``payments`` and ``credit_unresolved`` are null unless ``current``:
    every month with a current version has an anomaly run on current evidence.
    """

    gross_value: str | None = Field(pattern=AGGREGATE)
    payments: int | None
    credit_unresolved: int | None
    current: bool
    label: str = POST_DISSOLUTION_LABEL


class TenantSummaryView(BaseModel):
    """The tenant's case evidence. ``potential_exposure`` is null unless current.

    ``exposure_by_status`` splits that figure by each case's live status, so decided cases
    can be told apart; it is empty whenever ``potential_exposure`` is null.
    """

    state: Literal["CURRENT", "REBUILDING", "STALE", "NONE"]
    coverage: Literal["COMPLETE", "PARTIAL", "NO_TARGETS"] | None
    potential_exposure: str | None = Field(pattern=EXPOSURE)
    label: str = LABEL
    counts: dict[str, int]
    covered_targets: int
    gap_targets: int
    historical: dict[str, str] | None
    sources: list[SourceView]
    provenance: Provenance | None
    exposure_by_status: dict[str, Annotated[str, Field(pattern=EXPOSURE)]]
    post_dissolution: PostDissolutionView


class RowsView(BaseModel):
    """A page of a case's members, flags, decisions or links."""

    items: list[dict[str, object]]
    next_cursor: str | None


class DecisionRequest(BaseModel):
    """The decision, on the version and revision the person saw."""

    decision: Decision
    expected_version: int = _VERSION
    revision_no: int = _VERSION


class DecisionResponse(BaseModel):
    """The decision and the case after it; ``replayed`` for a repeated request."""

    decision_id: UUID
    decision: str
    final: bool
    replayed: bool
    case: CaseSummaryView


def case_service(request: Request) -> CaseService:
    """The configured case service, or 503.

    Args:
        request (Request): The request; its app holds the service.

    Returns:
        CaseService: The service.

    Raises:
        ServiceUnavailableError: If sign-in (and so cases) isn't configured.
    """
    service: CaseService | None = getattr(request.app.state, "cases", None)
    if service is None:
        raise ServiceUnavailableError("cases are not configured")
    return service


Cases = Annotated[CaseService, Depends(case_service)]
_CONFLICT: dict[int | str, dict[str, object]] = {
    409: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "conflict_version, not_decidable, evidence_not_current or "
        "idempotency_conflict",
    },
    422: {
        "model": Problem,
        "content": {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": "invalid_request",
    },
}


def _summary(s: CaseSummary) -> CaseSummaryView:
    return CaseSummaryView(
        id=s.id, family=s.family, status=s.status, severity=s.severity,
        amount=s.amount, members=s.members, potential_exposure=s.exposure,
        evidence_current=s.evidence_current, incomplete_reasons=list(s.reasons),
        version=s.version, revision_no=s.revision_no,
        sources=[SourceView(code=x.code, name=x.name) for x in s.sources],
        suppliers=list(s.suppliers), provenance=s.provenance,
    )  # fmt: skip


def _detail(d: CaseDetail) -> CaseDetailView:
    return CaseDetailView(
        case=_summary(d.summary), anchor_payment_id=d.anchor_payment_id,
        superseded_by=d.superseded_by, origin_case_id=d.origin_case_id,
        decisions=[
            DecisionView(id=x.id, decision=x.decision, final=x.final,
                         case_version=x.case_version, revision_no=x.revision_no,
                         actor_role=x.actor_role, decided_at=x.decided_at)
            for x in d.decisions
        ],
        decisions_total=d.decisions_total, links=list(d.links), links_total=d.links_total,
    )  # fmt: skip


def _decision(r: DecisionResult) -> DecisionResponse:
    return DecisionResponse(
        decision_id=r.decision_id, decision=r.decision, final=r.final, replayed=r.replayed,
        case=_summary(r.case),
    )  # fmt: skip


def cases_router() -> APIRouter:
    """Build the case routes.

    Returns:
        APIRouter: Routes under ``/api/v1/cases``.
    """
    router = APIRouter(prefix="/api/v1/cases", tags=["cases"], responses={**_REFUSALS})

    # Declared before the UUID routes, so "summary" is never read as a case id.
    @router.get("/summary")
    async def summary(
        service: Cases, token: Token, tenant: TenantHeader = None
    ) -> TenantSummaryView:
        """Return the tenant's case evidence: state, coverage, aggregate and live counts.

        Args:
            service (CaseService): The case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            TenantSummaryView: The summary.
        """
        s = await service.summary(token, tenant)
        return TenantSummaryView(
            state=s.state, coverage=s.coverage, potential_exposure=s.aggregate,
            counts=s.counts, covered_targets=s.covered_targets, gap_targets=s.gap_targets,
            historical=s.historical,
            sources=[SourceView(code=x.code, name=x.name) for x in s.sources],
            provenance=s.provenance, exposure_by_status=s.exposure_by_status,
            post_dissolution=PostDissolutionView(
                gross_value=s.post_dissolution.gross_value,
                payments=s.post_dissolution.payments,
                credit_unresolved=s.post_dissolution.credit_unresolved,
                current=s.post_dissolution.current,
            ),
        )  # fmt: skip

    @router.get("", responses=_CONFLICT)
    async def list_cases(
        service: Cases,
        token: Token,
        tenant: TenantHeader = None,
        status: Annotated[list[Status] | None, Query()] = None,
        family: Literal["SAME_SUPPLIER", "NEAR_ALIAS"] | None = None,
        severity: Literal["HIGH", "MEDIUM", "LOW"] | None = None,
        limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        offset: Annotated[int, Query(ge=0, le=OFFSET_MAX)] = 0,
        q: Annotated[str | None, Query(max_length=SEARCH_MAX)] = None,
        source: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9-]{0,31}$")] = None,
    ) -> CasePageView:
        """Return a page of cases, highest severity and exposure first.

        Args:
            service (CaseService): The case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (list[str] | None): Statuses; open ones by default.
            family (str | None): A family filter.
            severity (str | None): A severity filter.
            limit (int): 1 to 100.
            cursor (str | None): The previous page's cursor.
            offset (int): Cases to skip, for numbered pages; not with a cursor.
            q (str | None): A case ID or its start, or part of a member's supplier name.
            source (str | None): Only cases with a payment from this data source.

        Returns:
            CasePageView: The page.
        """
        page = await service.list_cases(
            token, tenant, status, family, severity, limit, cursor, q, source, offset
        )
        return CasePageView(
            items=[_summary(s) for s in page.items], next_cursor=page.next_cursor,
            generation=page.generation, total=page.total,
        )  # fmt: skip

    @router.get("/{case_id}")
    async def detail(
        case_id: UUID, service: Cases, token: Token, tenant: TenantHeader = None
    ) -> CaseDetailView:
        """Return one case with its bounded history.

        Args:
            case_id (UUID): The case.
            service (CaseService): The case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            CaseDetailView: The case.
        """
        return _detail(await service.detail(token, tenant, case_id))

    @router.get("/{case_id}/{kind}", responses=_CONFLICT)
    async def rows(
        case_id: UUID,
        kind: Literal["members", "flags", "decisions", "links"],
        service: Cases,
        token: Token,
        tenant: TenantHeader = None,
        limit: Annotated[int, Query(ge=1, le=DETAIL_PAGE_MAX)] = 100,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ) -> RowsView:
        """Return a page of a case's members, flags, decisions or links.

        Args:
            case_id (UUID): The case.
            kind (str): ``members``, ``flags``, ``decisions`` or ``links``.
            service (CaseService): The case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            limit (int): 1 to 200.
            cursor (str | None): The previous page's cursor.

        Returns:
            RowsView: The rows.
        """
        items, next_cursor = await service.page(token, tenant, kind, case_id, limit, cursor)
        return RowsView(items=items, next_cursor=next_cursor)

    @router.post("/{case_id}/decisions", responses=_CONFLICT)
    async def decide(
        case_id: UUID,
        body: DecisionRequest,
        service: Cases,
        token: Token,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        tenant: TenantHeader = None,
    ) -> DecisionResponse:
        """Record a person's decision on the version and revision they saw.

        Args:
            case_id (UUID): The case.
            body (DecisionRequest): The decision and the quoted version and revision.
            service (CaseService): The case use cases.
            token (str): The bearer access token.
            idempotency_key (UUID): The ``Idempotency-Key`` header.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            DecisionResponse: The decision and the case after it.
        """
        result = await service.decide(
            token, tenant, case_id, body.decision, body.expected_version, body.revision_no,
            idempotency_key,
        )  # fmt: skip
        return _decision(result)

    return router
