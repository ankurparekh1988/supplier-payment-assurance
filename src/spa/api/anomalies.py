"""Anomaly cases: read them, and record a person's decision (SPA-16).

Under ``/api/v1/cases/anomalies``, registered before the duplicate case routes so the
path is never read as a case id. Roles, ``X-Tenant``, the ``Idempotency-Key`` and the
refusals are those of duplicate cases. Amounts are exact strings. A case's exposure is
only for a payment after dissolution, and is never a confirmed loss.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field

from spa.api.auth import _REFUSALS, TenantHeader, Token
from spa.api.cases import _CONFLICT, _VERSION, MONEY
from spa.app.anomaly_cases import (
    PAGE_MAX,
    AnomalyCaseService,
    AnomalyDecisionResult,
    AnomalyDetail,
    AnomalySummary,
)
from spa.app.errors import ServiceUnavailableError
from spa.domain.anomaly_cases import Decision
from spa.domain.sources import source_name

SIGNED_MONEY = r"^-?[0-9]{1,12}\.[0-9]{2}$"
Status = Literal["REVIEW_REQUIRED", "CONFIRMED_BY_HUMAN", "DISMISSED_BY_HUMAN", "SUPERSEDED"]
Kind = Literal["UNMATCHED_CREDIT", "POST_DISSOLUTION", "UNUSUAL_AMOUNT", "OFF_CYCLE"]
Severity = Literal["HIGH", "MEDIUM", "LOW"]
DecisionCode = Literal["NO_ISSUE", "CREDIT_CLEARED", "RECOVERY_REQUESTED", "BUDGET_HOLDER_QUERY"]
"""The decision codes, inline: the duplicate cases' ``Decision`` schema keeps its name."""


class AnomalyCaseView(BaseModel):
    """An anomaly case: one flagged payment, its rules, status and version."""

    id: UUID
    payment_id: UUID
    source: str
    source_name: str
    period: str
    payment_date: str
    supplier: str | None
    status: Status
    severity: Severity
    kinds: list[Kind]
    amount: str = Field(pattern=SIGNED_MONEY)
    exposure: str | None = Field(
        pattern=MONEY,
        description="Payments after dissolution only; null once superseded, when no rule "
        "flags the payment on current evidence.",
    )
    credit_unresolved: bool
    evidence_current: bool
    version: int
    card_payment: bool | None = Field(description="Paid by procurement card, where published.")


class AnomalyPageView(BaseModel):
    """A page of anomaly cases, highest severity and amount first."""

    items: list[AnomalyCaseView]
    next_cursor: str | None
    gaps: dict[str, int] = Field(
        description="Rows not evaluated, by KIND.REASON, over each target's latest run; "
        "whatever the filters. A gap is never a clear result."
    )


class RuleOutcomeView(BaseModel):
    """One rule's outcome for the payment, with what the rule read.

    Flagged, clear, a gap with its reason, or not applicable.
    """

    kind: Kind
    verdict: Literal["FLAGGED", "CLEAR", "GAP", "NOT_APPLICABLE"]
    gap: str | None
    evidence: dict[str, str]


class AnomalyDecisionView(BaseModel):
    """A recorded decision (who decided is in the audit log, not here)."""

    id: UUID
    decision: str
    final: bool
    case_version: int
    actor_role: str
    decided_at: str


class HistoryPaymentView(BaseModel):
    """An earlier payment the history rules used."""

    payment_id: UUID
    payment_date: str
    amount: str = Field(pattern=MONEY)
    card_payment: bool | None


class AnomalyDetailView(BaseModel):
    """A case with every rule's outcome in its head run and its latest 20 decisions."""

    case: AnomalyCaseView
    head_run_id: UUID
    reversal: str | None
    credit_id: UUID | None
    rules: list[RuleOutcomeView]
    decisions: list[AnomalyDecisionView]
    history: list[HistoryPaymentView] = Field(
        description="The earlier payments both history rules used, as published by the "
        "as-of month, in canonical order; empty when the rules had no history."
    )


class AnomalyDecisionRequest(BaseModel):
    """The decision, on the version the person saw."""

    model_config = {"extra": "forbid"}

    decision: DecisionCode
    expected_version: int = _VERSION


class AnomalyDecisionResponse(BaseModel):
    """The decision and the case after it; ``replayed`` for a repeated request."""

    decision_id: UUID
    decision: str
    final: bool
    replayed: bool
    case: AnomalyCaseView


def anomaly_service(request: Request) -> AnomalyCaseService:
    """The configured anomaly case service, or 503.

    Args:
        request (Request): The request; its app holds the service.

    Returns:
        AnomalyCaseService: The service.

    Raises:
        ServiceUnavailableError: If sign-in (and so cases) isn't configured.
    """
    service: AnomalyCaseService | None = getattr(request.app.state, "anomalies", None)
    if service is None:
        raise ServiceUnavailableError("cases are not configured")
    return service


Anomalies = Annotated[AnomalyCaseService, Depends(anomaly_service)]


def _case(s: AnomalySummary) -> AnomalyCaseView:
    return AnomalyCaseView(
        id=s.id, payment_id=s.payment_id, source=s.source, source_name=source_name(s.source),
        period=s.period.isoformat(), payment_date=s.payment_date.isoformat(),
        supplier=s.supplier, status=s.status, severity=s.severity,
        kinds=list(s.kinds), amount=s.amount, exposure=s.exposure,
        credit_unresolved=s.credit_unresolved, evidence_current=s.evidence_current,
        version=s.version, card_payment=s.card_payment,
    )  # fmt: skip


def _detail(d: AnomalyDetail) -> AnomalyDetailView:
    return AnomalyDetailView(
        case=_case(d.case), head_run_id=d.head_run_id, reversal=d.reversal,
        credit_id=d.credit_id,
        rules=[RuleOutcomeView(kind=r.kind, verdict=r.verdict, gap=r.gap,
                               evidence=r.evidence) for r in d.rules],
        decisions=[
            AnomalyDecisionView(id=x.id, decision=x.decision, final=x.final,
                                case_version=x.case_version, actor_role=x.actor_role,
                                decided_at=x.decided_at)
            for x in d.decisions
        ],
        history=[
            HistoryPaymentView(payment_id=h.payment_id, payment_date=h.payment_date.isoformat(),
                               amount=h.amount, card_payment=h.card_payment)
            for h in d.history
        ],
    )  # fmt: skip


def _decision(r: AnomalyDecisionResult) -> AnomalyDecisionResponse:
    return AnomalyDecisionResponse(
        decision_id=r.decision_id, decision=r.decision, final=r.final, replayed=r.replayed,
        case=_case(r.case),
    )  # fmt: skip


def anomalies_router() -> APIRouter:
    """Build the anomaly case routes.

    Returns:
        APIRouter: Routes under ``/api/v1/cases/anomalies``.
    """
    router = APIRouter(
        prefix="/api/v1/cases/anomalies", tags=["anomalies"], responses={**_REFUSALS}
    )

    @router.get("", responses=_CONFLICT)
    async def list_cases(
        service: Anomalies,
        token: Token,
        tenant: TenantHeader = None,
        status: Annotated[list[Status] | None, Query()] = None,
        kind: Kind | None = None,
        severity: Severity | None = None,
        limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ) -> AnomalyPageView:
        """Return a page of anomaly cases, highest severity and amount first.

        Args:
            service (AnomalyCaseService): The anomaly case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            status (list[str] | None): Statuses; open ones by default.
            kind (str | None): Only cases flagged by this rule.
            severity (str | None): A severity filter.
            limit (int): 1 to 100.
            cursor (str | None): The previous page's cursor.

        Returns:
            AnomalyPageView: The page.
        """
        page = await service.list_cases(token, tenant, status, kind, severity, cursor, limit)
        return AnomalyPageView(
            items=[_case(s) for s in page.items], next_cursor=page.next_cursor, gaps=page.gaps
        )

    @router.get("/{case_id}")
    async def detail(
        case_id: UUID, service: Anomalies, token: Token, tenant: TenantHeader = None
    ) -> AnomalyDetailView:
        """Return one anomaly case with its rule outcomes and decisions.

        Args:
            case_id (UUID): The case.
            service (AnomalyCaseService): The anomaly case use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            AnomalyDetailView: The case.
        """
        return _detail(await service.detail(token, tenant, case_id))

    @router.post("/{case_id}/decisions", responses=_CONFLICT)
    async def decide(
        case_id: UUID,
        body: AnomalyDecisionRequest,
        service: Anomalies,
        token: Token,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        tenant: TenantHeader = None,
    ) -> AnomalyDecisionResponse:
        """Record a person's decision on the version they saw.

        Args:
            case_id (UUID): The case.
            body (AnomalyDecisionRequest): The decision and the quoted version.
            service (AnomalyCaseService): The anomaly case use cases.
            token (str): The bearer access token.
            idempotency_key (UUID): The ``Idempotency-Key`` header.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            AnomalyDecisionResponse: The decision and the case after it.
        """
        result = await service.decide(
            token,
            tenant,
            case_id,
            Decision(body.decision),
            body.expected_version,
            idempotency_key,
        )
        return _decision(result)

    return router
