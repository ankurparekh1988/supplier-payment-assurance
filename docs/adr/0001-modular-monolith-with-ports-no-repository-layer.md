# ADR 0001: Modular monolith with ports, no repository layer

**Status:** Accepted; package boundaries implemented

## Context

The service has a handful of real external dependencies (database, queue, AI services, Companies House) and one team.

## Decision

One Python package with layers (`domain`, `app`, `db`, `adapters`, `api`, `worker`). Ports (Protocols) only where substitution is real. No repository-per-entity layer: tests use real PostgreSQL because constraints and row-level security are part of the behaviour.

## Consequences

Fewer seams and less ceremony. Boundaries are enforced by import-linter contracts and an AST check in CI rather than by abstractions.
