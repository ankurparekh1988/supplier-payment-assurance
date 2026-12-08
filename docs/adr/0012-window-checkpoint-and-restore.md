# ADR 0012: Window checkpoint and restore

**Status:** Accepted. The database side (window state, admission, checkpoint, restore and
verification) is implemented and tested locally; it isn't deployed yet.

## Context

Development environments are torn down between work windows, but accepted work must survive.

## Decision

Quiesce, drain, fence writers, then dump and verify by an actual restore before teardown; restore before reopening. Teardown is blocked if verification fails.

## Consequences

Pending work and decisions persist across windows; checkpoint retention is bounded.
