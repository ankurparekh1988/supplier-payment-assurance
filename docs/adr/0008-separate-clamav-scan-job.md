# ADR 0008: Separate ClamAV scan job

**Status:** Accepted design (planned)

## Context

ClamAV needs roughly a gigabyte of memory for its signatures; the rest of the worker does not.

## Decision

Uploads are scanned by a dedicated job built from a pinned ClamAV image, with signatures refreshed by image rebuilds rather than live downloads.

## Consequences

The main worker stays small; scanning fails closed on stale or missing signatures.
