# ADR 0007: Azure Container Apps (Consumption) with a defined fallback

**Status:** Accepted design (planned)

## Context

Hosting must scale to zero between work windows.

## Decision

Container Apps on the Consumption plan, API plus event-driven and scheduled jobs. If an unexpected environment charge appears, a priced move to App Service is reviewed; the worker guarantees must be preserved.

## Consequences

Low idle cost; the fallback is a documented decision, not pre-built infrastructure.
