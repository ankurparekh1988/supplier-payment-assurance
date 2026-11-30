# ADR 0010: UK Sanctions List ingested as XML

**Status:** Accepted design (planned)

## Context

The FCDO publishes the same list as CSV and XML; the CSV is denormalized and loses some formatting.

## Decision

Ingest the official XML with a secure parser (no external entities, no network) validated against the published XSD; keep the last known good version on failure.

## Consequences

Nested names and identifiers arrive intact; a stale or invalid list makes screening pending, never negative.
