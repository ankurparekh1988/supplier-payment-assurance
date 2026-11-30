# ADR 0005: PostgreSQL hybrid retrieval

**Status:** Accepted design (planned)

## Context

The agent needs council financial rules effective on a given date, isolated per tenant.

## Decision

PostgreSQL full-text search plus pgvector, fused by reciprocal rank fusion, in the same database and under the same row-level security. Tuned on a development split only; hybrid ships only if it beats keyword search on held-out data.

## Consequences

No separate search service; retrieval quality is measured, not assumed.
