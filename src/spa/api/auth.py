"""Authentication routes and the problem+json mapping for refusals (contract 5).

The subject comes only from the verified bearer token. ``X-Tenant`` selects among the
subject's own tenants and nothing else; no header, body or query parameter can name a
subject or a role. Refusals use one generic title per code; the reason goes to logs.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from spa.app.errors import (
    AuthError,
    InvalidRequestError,
    ServiceUnavailableError,
    UnauthenticatedError,
)
from spa.app.identity import AUDIT_PAGE_MAX, SIGN_IN_NONCE_LIFE, IdentityService
from spa.app.lifecycle import WindowClosedError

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
    "forbidden": "Forbidden",
    "not_found": "Not found",
    "conflict": "Conflict",
    "conflict_version": "The case has changed",
    "not_decidable": "The case can't be decided now",
    "evidence_not_current": "The case's evidence isn't current",
    "idempotency_conflict": "Idempotency key already used",
    "retry_later": "Retry the same request later",
    "service_unavailable": "Service unavailable",
    "rate_limited": "Too many requests",
    "invalid_request": "Invalid request",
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


async def _on_window_closed(request: Request, exc: Exception) -> JSONResponse:
    # The database refused the transaction: the hosted window isn't open (or is closing).
    logger.info("request refused: service_unavailable (window not open)")
    return problem(ServiceUnavailableError("window not open"))


async def _on_invalid_request(request: Request, exc: Exception) -> JSONResponse:
    # FastAPI's default 422 body echoes the rejected input, which may be a token. Log
    # only how many fields failed, never their values or the validation context.
    count = len(exc.errors()) if isinstance(exc, RequestValidationError) else 0
    logger.info("request refused: invalid_request (%d invalid fields)", count)
    return problem(InvalidRequestError("invalid request"))


async def _no_store(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        # Every API answer is private to its caller.
        response.headers["Cache-Control"] = "no-store"
    return response


def install_problem_handler(app: FastAPI) -> None:
    """Map refusals and malformed requests to problem+json, and document them that way.

    Args:
        app (FastAPI): The application.
    """
    app.add_exception_handler(AuthError, _on_auth_error)
    app.add_exception_handler(WindowClosedError, _on_window_closed)
    app.add_exception_handler(RequestValidationError, _on_invalid_request)
    app.middleware("http")(_no_store)

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            # Refusals are only ever problem+json; drop the default JSON alternative.
            for operation in (o for path in schema["paths"].values() for o in path.values()):
                responses = operation.get("responses", {})
                if "422" in responses:
                    responses["422"] = {
                        "description": "invalid_request: malformed input (never echoed)",
                        "content": {PROBLEM: _PROBLEM_REF},
                    }
                for response in responses.values():
                    content = response.get("content", {})
                    if PROBLEM in content:
                        content.pop("application/json", None)
            for unused in ("HTTPValidationError", "ValidationError"):
                schema.get("components", {}).get("schemas", {}).pop(unused, None)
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
        (404, "not_found: unknown or foreign tenant or object"),
        (503, "service_unavailable: signing keys or sign-in configuration unavailable"),
    )
}


_RATE_LIMITED: dict[int | str, dict[str, object]] = {
    429: {
        "model": Problem,
        "content": {PROBLEM: _PROBLEM_REF},
        "description": "rate_limited: too many step-up requests from this person or in total",
    }
}


class EngagementView(BaseModel):
    """An auditor's engagement scope."""

    id: UUID
    period_start: date
    period_end: date
    record_classes: list[str]


class MeView(BaseModel):
    """The caller as the API sees them; the organisation is named, people never are."""

    tenant_id: UUID
    tenant_name: str | None
    roles: list[str]
    # What the roles allow, from the server's one permission table: the UI shows only what
    # the person may use and keeps no role list of its own. The server still enforces.
    permissions: list[str]
    engagement: EngagementView | None
    fresh_auth_at: datetime | None
    idle_minutes: int = Field(description="Minutes without a request before the session ends.")


class ChallengeView(BaseModel):
    """A nonce for an interactive sign-in, returned once."""

    nonce: str
    expires_in: int = Field(description="Seconds until the nonce expires.")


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


_ISO_WITH_OFFSET = re.compile(r"\d{4}-\d{2}-\d{2}T[0-9:.]+(Z|[+-]\d{2}:\d{2})")


def _aware_utc(value: str) -> datetime:
    # An explicit offset only: a naive or numeric time would be read in some local zone.
    if not _ISO_WITH_OFFSET.fullmatch(value):
        raise InvalidRequestError("audit cursor time needs an ISO 8601 offset")
    try:
        # Normalizing can overflow at the calendar's edges, e.g. 0001-01-01T00:00+01:00.
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        raise InvalidRequestError("audit cursor time is not a valid time") from None


def auth_router() -> APIRouter:
    """Build the authentication and audit routes.

    Returns:
        APIRouter: Routes under ``/api/v1``.
    """
    router = APIRouter(prefix="/api/v1", responses=_REFUSALS)

    @router.get("/me", tags=["identity"])
    async def me(service: Service, token: Token, tenant: TenantHeader = None) -> MeView:
        """Return the caller's tenant and its name, roles, engagement and session freshness.

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.

        Returns:
            MeView: The caller, without identifiers.
        """
        async with service.authorize(token, tenant) as request:
            principal = request.principal
            name = await request.transaction.tenant_name()
        engagement = principal.engagement
        return MeView(
            tenant_id=principal.tenant_id,
            tenant_name=name,
            roles=sorted(role.value for role in principal.roles),
            permissions=sorted(p.value for p in principal.permissions),
            engagement=EngagementView(
                id=engagement.id,
                period_start=engagement.period_start,
                period_end=engagement.period_end,
                record_classes=sorted(c.value for c in engagement.record_classes),
            )
            if engagement
            else None,
            fresh_auth_at=principal.step_up_at,
            idle_minutes=int(service.idle.total_seconds() // 60),
        )

    @router.post("/sign-in/nonce", tags=["identity"])
    async def sign_in_nonce(service: Service, response: Response) -> ChallengeView:
        """Issue the nonce a first sign-in carries. Needs no token: nobody has signed in yet.

        Args:
            service (IdentityService): The identity use cases.
            response (Response): Used to forbid caching.

        Returns:
            ChallengeView: The signed nonce, valid for ten minutes.
        """
        response.headers["Cache-Control"] = "no-store"
        return ChallengeView(
            nonce=service.sign_in_nonce(), expires_in=int(SIGN_IN_NONCE_LIFE.total_seconds())
        )

    @router.post("/step-up/challenge", tags=["identity"], responses=_RATE_LIMITED)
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

    @router.post("/step-up/complete", status_code=204, tags=["identity"], responses=_RATE_LIMITED)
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
        after_occurred_at: Annotated[
            str | None,
            Query(description="Cursor: the last event's occurred_at, ISO 8601 with offset."),
        ] = None,
        after_id: UUID | None = None,
    ) -> AuditPage:
        """Read the tenant's audit log, oldest first (admin only).

        Args:
            service (IdentityService): The identity use cases.
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            limit (int): Page size, 1 to 100.
            after_occurred_at (str | None): Cursor time: the last event seen, ISO 8601
                with an explicit offset.
            after_id (UUID | None): Cursor id: the last event seen.

        Returns:
            AuditPage: The next page.
        """
        if (after_occurred_at is None) != (after_id is None):
            raise InvalidRequestError("partial audit cursor")
        cursor = None
        if after_occurred_at is not None and after_id is not None:
            cursor = (_aware_utc(after_occurred_at), after_id)
        events = await service.audit_events(token, tenant, cursor, limit)
        return AuditPage(
            items=[AuditEventView.model_validate(e, from_attributes=True) for e in events]
        )

    return router
