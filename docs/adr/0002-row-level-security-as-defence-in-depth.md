# ADR 0002: Row-level security as defence in depth

**Status:** Accepted design (planned)

## Context

Tenant isolation is the most important property; a single missed filter in application code would leak data.

## Decision

Authorization happens in use cases from a server-side `Principal`. PostgreSQL forced RLS repeats the tenant boundary on every tenant table, with a transaction-local tenant setting and non-owner, `NOBYPASSRLS` runtime roles. Extra restrictions (compliance-only rows, auditor engagements) are RESTRICTIVE policies, so they are ANDed with the tenant policy.

## Consequences

Two independent controls. An unset tenant returns zero rows rather than erroring or leaking.
