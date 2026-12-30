# ADR 0010: UK Sanctions List ingested as XML

**Status:** Accepted; implemented (tested offline)

## Context

The FCDO publishes the same list as CSV and XML; the CSV is denormalized and loses some formatting.

## Decision

Ingest the official XML with a secure parser (no external entities, no network, no document type declarations) validated against the published XSD, or against the required fields alone when no schema is published for the file. Keep every version and attempt; the latest attempt decides the active list, so a failure is never masked by an older success. Nothing rolls back: after a failure, only the last version can return, by loading its own file again, and an older file is refused.

## Consequences

Nested names and identifiers arrive intact; a missing or invalid list makes screening not screened, never negative, until a valid file loads.
