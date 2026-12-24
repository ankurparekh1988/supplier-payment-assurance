# ADR 0018: Sealed evidence and model-visible citations

**Status:** Accepted design; the evidence seal, typed facts and request manifest are implemented and tested offline. The citation validator and draft persistence are also built and tested offline ([ADR 0019](0019-typed-case-file-draft.md)).

## Context

A draft is reviewable only if every claim traces to evidence the analyst could see and the model actually received. A citation to a live row can change after the draft is written. Rendering whole rows as screened text breaks the link between a displayed value and its field, because redaction can cut across field boundaries.

## Decision

- **A content seal over immutable sources.** Every row a tool releases becomes evidence:
  - its ID is `ev1:` plus the SHA-256 of canonical JSON over everything but the ID: kind, tenant, case, revision, source binding, fields, provenance and class;
  - canonical JSON uses sorted keys, integer minor units, ISO dates and NFC strings;
  - the source binding names an immutable row.
- **Register everything returned.** Every released row is registered, whether or not the model saw it.
- **Typed facts for the model.** The model receives typed facts built by trusted code from integers, dates, closed codes and opaque run refs. Their type refuses any other string. Untrusted text travels only as screened text slots, one per distinct supplier name.
- **A manifest per model request.** Each request records every ref, path, evidence ID, type, unit and exact displayed value. Only entries of the manifest of the request that produced a draft are citable.
- **Two separate checks per citation.** The source check: the evidence is registered in this run and its seal re-verifies. The visibility check: the ref, path, type, unit and value appear in that request's manifest, with matching run and request numbers. Numbers are recomputed deterministically. Groundedness is evaluated separately; structural checks don't establish it.

## Consequences

- A value seen only in an earlier turn, a field the model was never shown, a raw original behind a redaction, or an equal amount moved to another payment can't be cited.
- Evidence IDs are stable across reruns over the same immutable rows, so a draft stays auditable after the case moves on.
- Rejected: citations to live rows, and whole-row screened text.
