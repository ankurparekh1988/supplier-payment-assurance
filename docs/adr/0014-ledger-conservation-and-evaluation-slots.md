# ADR 0014: Ledger conservation and evaluation slots

**Status:** Accepted design (planned)

## Context

Evaluation runs need a guaranteed budget without double counting.

## Decision

Claiming a run encumbers its whole budget; child calls debit only the run; unspent budget returns only after every call settles. Each paid evaluation consumes a single-use authorization slot.

## Consequences

No double spending of headroom; a resumed run can't repeat completed cases.
