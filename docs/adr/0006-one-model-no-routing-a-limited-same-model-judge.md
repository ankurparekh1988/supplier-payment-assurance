# ADR 0006: One model, no routing, a limited same-model judge

**Status:** Accepted design (planned). Where the chat model is processed is amended by [ADR 0016](0016-global-standard-for-generated-demo-data-only.md), now [ADR 0020](0020-model-input-synthetic-or-open-licensed-published-data.md).

## Context

Model choice is constrained by UK data processing; routing adds evaluation cost.

## Decision

A single UK-processed chat model. No per-request routing. A same-model judge scores narrative quality only, inside the evaluation, with deterministic safety gates that it cannot override.

## Consequences

Simpler and cheaper to evaluate; the judge's correlated-error limitation is reported, not hidden.
