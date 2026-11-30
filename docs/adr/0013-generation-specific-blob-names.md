# ADR 0013: Generation-specific blob names

**Status:** Accepted design (planned)

## Context

Delayed uploads or deletes could overwrite or remove newer content stored under the same name.

## Decision

Each upload intent gets a never-reused generation in the object name; state changes are compare-and-swap on that generation.

## Consequences

Stale operations only ever touch their own object.
