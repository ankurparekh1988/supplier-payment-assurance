# ADR 0015: Trusted evaluation gate and attestation

**Status:** Accepted design (planned)

## Context

The code under evaluation must not be able to influence its own verdict.

## Decision

The evaluation workflow runs from the protected branch with gate code from a protected tag, calls models through a trusted broker, and signs its verdict; deployment verifies the signature and every gate.

## Consequences

Editing the candidate can't change the gate; the shared CI runner is an acknowledged cooperative boundary.
