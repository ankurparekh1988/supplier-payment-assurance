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


class InvalidTokenError(Exception):
    """Raised by a token verifier: the token is not acceptable."""


class KeysUnavailableError(Exception):
    """Raised by a token verifier: signing keys couldn't be obtained in time."""
