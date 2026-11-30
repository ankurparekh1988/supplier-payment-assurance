# ADR 0003: Transactional outbox, Storage Queue and a direct Python worker

**Status:** Accepted design (planned)

## Context

Background work must survive crashes and redelivery without duplicate effects.

## Decision

Business changes and an outbox row commit together; a dispatcher publishes after commit. The outbox row holds the lease, generation and terminal state, so acquisition, renewal, failure and completion serialize on one row. Consumers record a dedup marker in the effect transaction. No Celery: the outbox already owns retries and state.

## Consequences

At-least-once delivery with exactly-once database effects; external calls are not claimed to be exactly-once.
