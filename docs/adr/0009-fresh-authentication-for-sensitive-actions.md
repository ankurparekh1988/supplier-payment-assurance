# ADR 0009: Fresh authentication for sensitive actions

**Status:** **Pending:** strategy confirmed by the Entra token capability check in the identity work item

## Context

Releasing a hold or exporting data should require a recent sign-in, but whether access tokens carry `auth_time` must be proven, not assumed.

## Decision

Use `auth_time` from access tokens if present; otherwise a server-side, nonce-bound step-up record. Absence of both fails closed.

## Consequences

Not implemented yet; this ADR will be updated with the verified mechanism.
