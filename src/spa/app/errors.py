"""Refusals the application layer raises; the API maps each to one problem code.

The message is for logs only and never reaches the client, which sees a generic title.
Messages never carry a token, a claim value or an identifier.
"""


class AuthError(Exception):
    """Base class: a request refused for an authentication or authorization reason."""

    code = "forbidden"
    status = 403


class UnauthenticatedError(AuthError):
    """No valid access token, or a failed step-up proof."""

    code = "unauthenticated"
    status = 401


class ReauthRequiredError(AuthError):
    """No live session: sign in again through the step-up flow."""

    code = "reauth_required"
    status = 401


class StepUpRequiredError(AuthError):
    """A sensitive action needs a fresh sign-in."""

    code = "step_up_required"
    status = 401


class TenantRequiredError(AuthError):
    """Several memberships and no ``X-Tenant`` header."""

    code = "tenant_required"
    status = 400


class ForbiddenError(AuthError):
    """Authenticated, but not allowed."""

    code = "forbidden"
    status = 403


class NotFoundError(AuthError):
    """An unknown or foreign tenant; existence is never revealed."""

    code = "not_found"
    status = 404


class ConflictError(AuthError):
    """The target moved on: another state or generation than the request expected."""

    code = "conflict"
    status = 409


class InvalidRequestError(AuthError):
    """The request is malformed. Nothing from it is echoed back or logged."""

    code = "invalid_request"
    status = 422


class ServiceUnavailableError(AuthError):
    """A dependency needed to decide (the signing keys) is unavailable."""

    code = "service_unavailable"
    status = 503


class RateLimitedError(AuthError):
    """Too many step-up requests: from this person, or in total. Try again shortly."""

    code = "rate_limited"
    status = 429


class VersionConflictError(ConflictError):
    """The case moved: another version or revision than the one quoted."""

    code = "conflict_version"


class NotDecidableError(ConflictError):
    """The case can't be decided now: incomplete, superseded or already decided."""

    code = "not_decidable"


class EvidenceNotCurrentError(ConflictError):
    """No current build holds the case's evidence: rebuilding, stale or absent."""

    code = "evidence_not_current"


class IdempotencyConflictError(ConflictError):
    """The idempotency key was already used for a different request."""

    code = "idempotency_conflict"


class RetryLaterError(ServiceUnavailableError):
    """The outcome is unknown or the request lost a race; the same request is safe again."""

    code = "retry_later"


class InvalidTokenError(Exception):
    """Raised by a token verifier: the token is not acceptable."""


class KeysUnavailableError(Exception):
    """Raised by a token verifier: signing keys couldn't be obtained in time."""
