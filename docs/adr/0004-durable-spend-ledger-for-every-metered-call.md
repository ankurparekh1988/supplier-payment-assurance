# ADR 0004: Durable spend ledger for every metered call

**Status:** Accepted design (planned)

## Context

AI and document services bill per call; budget alerts arrive too late to stop spend.

## Decision

Every metered call reserves its maximum cost in a durable ledger before it is sent, through a single metered client. Unknown outcomes are held at their maximum. A kill switch lives on the ledger's month row.

## Consequences

Spend is bounded by cooperative, checked limits; an estimator error is detected and disables further calls rather than being silently absorbed.
