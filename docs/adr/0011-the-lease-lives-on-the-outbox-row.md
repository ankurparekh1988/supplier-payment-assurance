# ADR 0011: The lease lives on the outbox row

**Status:** Accepted design (planned)

## Context

A separate lease table can't atomically fence a stale worker against a new owner.

## Decision

Lease owner, generation and expiry are columns of the outbox row; the final effect transaction locks that row with the fence predicate.

## Consequences

A paused worker can't commit after takeover; no extra table to keep consistent.
