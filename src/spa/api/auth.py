"""Authentication routes and the problem+json mapping for refusals (contract 5).

The subject comes only from the verified bearer token. ``X-Tenant`` selects among the
subject's own tenants and nothing else; no header, body or query parameter can name a
subject or a role. Refusals use one generic title per code; the reason goes to logs.
"""

import logging
from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from spa.app.errors import AuthError, ServiceUnavailableError, UnauthenticatedError
from spa.app.identity import AUDIT_PAGE_MAX, IdentityService

logger = logging.getLogger(__name__)

PROBLEM = "application/problem+json"
MAX_ID_TOKEN = 16 * 1024


class Problem(BaseModel):
    """RFC 9457 problem details, with a stable ``code``."""

    type: str = "about:blank"
    title: str
    status: int
    code: str


_TITLES = {
    "unauthenticated": "Authentication required",
    "reauth_required": "Sign in again",
    "step_up_required": "Fresh sign-in required",
    "tenant_required": "Choose a tenant",
    "forbidden": "ForbiddenError",
    "not_found": "Not found",
    "service_unavailable": "Service unavailable",
}


def problem(exc: AuthError) -> JSONResponse:
    """Render a refusal as problem+json, with the authentication challenge on 401.

    Args:
        exc (AuthError): The refusal.

    Returns:
        JSONResponse: The response; never cached.
    """
    body = Problem(title=_TITLES[exc.code], status=exc.status, code=exc.code)
    headers = {"Cache-Control": "no-store"}
    if exc.code == "step_up_required":
        headers["WWW-Authenticate"] = 'Bearer error="insufficient_user_authentication"'
    elif exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        body.model_dump(), status_code=exc.status, headers=headers, media_type=PROBLEM
    )


async def _on_auth_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AuthError)  # noqa: S101 - registered for AuthError only
    # Reasons are fixed phrases and exception class names, never token or claim values.
    logger.info("request refused: %s (%s)", exc.code, exc)
    return problem(exc)


def install_problem_handler(app: FastAPI) -> None:
    """Map every :class:`AuthError` to problem+json, and document it that way.

    Args:
        app (FastAPI): The application.
    """
    app.add_exception_handler(AuthError, _on_auth_error)

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            # Refusals are only ever problem+json; drop the default JSON alternative.
            for operation in (o for path in schema["paths"].values() for o in path.values()):
                for response in operation.get("responses", {}).values():
                    content = response.get("content", {})
                    if PROBLEM in content:
                        content.pop("application/json", None)
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def identity_service(request: Request) -> IdentityService:
    """The configured identity service, or 503 when sign-in isn't configured.

    Args:
        request (Request): The request; its app holds the service.

    Returns:
        IdentityService: The service.

    Raises:
        ServiceUnavailableError: If authentication isn't configured.
    """
    service: IdentityService | None = getattr(request.app.state, "identity", None)
    if service is None:
        raise ServiceUnavailableError("authentication is not configured")
    return service


_BEARER = HTTPBearer(auto_error=False, description="Entra access token for this API.")


def bearer_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
) -> str:
    """Extract the bearer token.

    Args:
        credentials (HTTPAuthorizationCredentials | None): The parsed ``Authorization``
            header, if it uses the Bearer scheme.

    Returns:
        str: The token.

    Raises:
        UnauthenticatedError: If there is no bearer token.
    """
    if credentials is None or not credentials.credentials.strip():
        raise UnauthenticatedError("no bearer token")
    return credentials.credentials.strip()


Service = Annotated[IdentityService, Depends(identity_service)]
Token = Annotated[str, Depends(bearer_token)]
TenantHeader = Annotated[
    str | None,
    Header(alias="X-Tenant", description="Tenant to act in; needed with several memberships."),
]

_PROBLEM_REF = {"schema": {"$ref": "#/components/schemas/Problem"}}
_REFUSALS: dict[int | str, dict[str, object]] = {
    status: {"model": Problem, "content": {PROBLEM: _PROBLEM_REF}, "description": description}
    for status, description in (
        (400, "tenant_required"),
        (401, "unauthenticated, reauth_required or step_up_required"),
        (403, "forbidden"),
        (404, "not_found: unknown or foreign tenant"),
        (503, "service_unavailable: signing keys or sign-in configuration unavailable"),
    )
}


class EngagementView(BaseModel):
    """An auditor's engagement scope."""

    id: UUID
    period_start: date
    period_end: date
    record_classes: list[str]


class MeView(BaseModel):
    """The caller as the API sees them; no identifiers or names."""

    tenant_id: UUID
    roles: list[str]
    engagement: EngagementView | None
    fresh_auth_at: datetime | None


class ChallengeView(BaseModel):
    """A step-up nonce, returned once."""

    nonce: str
    expires_in: int = Field(description="Seconds until the challenge expires.")


class StepUpProof(BaseModel):
    """The ID token from the interactive sign-in that carried the nonce."""

    id_token: str = Field(min_length=1, max_length=MAX_ID_TOKEN)


class AuditEventView(BaseModel):
    """One audit event: bounded metadata only."""

    id: UUID
    occurred_at: datetime
    actor_kind: str
    actor_pseudonym: str
    action: str
    object_type: str
    object_id: UUID | None
    outcome: str
    reason: str | None


class AuditPage(BaseModel):
    """A page of audit events, oldest first; pass the last event as the next cursor."""

    items: list[AuditEventView]


def auth_router() -> APIRouter:
    """Build the authentication and audit routes.

    Returns:
        APIRouter: Routes under ``/api/v1``.
    """
    router = APIRouter(prefix="/api/v1", responses=_REFUSALS)

    @router.get("/me", tags=["identity"])
    async def me(service: Service, token: Token, tenant: TenantHeader = None) -> MeView:
        """Return the caller's tenant, roles, engagement and session freshness.

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            MeView: The caller, without identifiers.
        """
        async with service.authorize(token, tenant) as request:
            principal = request.principal
        engagement = principal.engagement
        return MeView(
            tenant_id=principal.tenant_id,
            roles=sorted(role.value for role in principal.roles),
            engagement=EngagementView(
                id=engagement.id,
                period_start=engagement.period_start,
                period_end=engagement.period_end,
                record_classes=sorted(c.value for c in engagement.record_classes),
            )
            if engagement
            else None,
            fresh_auth_at=principal.step_up_at,
        )

    @router.post("/step-up/challenge", tags=["identity"])
    async def challenge(
        service: Service, token: Token, response: Response, tenant: TenantHeader = None
    ) -> ChallengeView:
        """Issue a one-use step-up nonce. Needs no session: it's how one starts.

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            response (Response): Used to forbid caching.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            ChallengeView: The nonce, valid for five minutes.
        """
        nonce = await service.issue_challenge(token, tenant)
        response.headers["Cache-Control"] = "no-store"
        return ChallengeView(nonce=nonce, expires_in=300)

    @router.post("/step-up/complete", status_code=204, tags=["identity"])
    async def complete(
        service: Service, token: Token, proof: StepUpProof, tenant: TenantHeader = None
    ) -> Response:
        """Verify the fresh sign-in and start or renew the session.

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            proof (StepUpProof): The ID token carrying the nonce.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            Response: 204 when the session is live and fresh.
        """
        await service.complete_step_up(token, tenant, proof.id_token)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/audit-events", tags=["audit"])
    async def audit_events(
        service: Service,
        token: Token,
        tenant: TenantHeader = None,
        limit: Annotated[int, Query(ge=1, le=AUDIT_PAGE_MAX)] = 50,
        after_occurred_at: datetime | None = None,
        after_id: UUID | None = None,
    ) -> AuditPage:
        """Read the tenant's audit log, oldest first (admin only).

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            limit (int): Page size, 1 to 100.
            after_occurred_at (datetime | None): Cursor time: the last event seen.
            after_id (UUID | None): Cursor id: the last event seen.

        Returns:
            AuditPage: The next page.
        """
        if (after_occurred_at is None) != (after_id is None):
            raise HTTPException(422, "after_occurred_at and after_id go together")
        cursor = (after_occurred_at, after_id) if after_occurred_at and after_id else None
        events = await service.audit_events(token, tenant, cursor, limit)
        return AuditPage(
            items=[AuditEventView.model_validate(e, from_attributes=True) for e in events]
        )

    return router
