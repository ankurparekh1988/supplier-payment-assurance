# ADR 0019: A typed case-file draft, rendered by the server

**Status:** Accepted design; implemented and tested offline with a scripted model. No model call is made: the worker stays fake by default.

## Context

An AI draft of a duplicate-case investigation is useful only if an analyst can check it line by line. A citation next to free text doesn't make the text true: "the later payment was nine thousand pounds" can sit beside a correct reference to the right payment. A draft is also written by a worker that can lose its lease, while analysts keep deciding the case, so a draft can go out of date before anyone reads it.

## Decision

- **Typed claims, server sentences.** The model returns `draft/2`: an assessment, claims over closed predicates (`same_gross`, `different_source_period`, `flagged_pair` and so on) that name issued refs and value paths, and closed codes for reasoning, missing information, next steps and limitations. No field holds free text.
- **The server checks and renders everything.** Each claim's source and visibility are checked against the sealed evidence and the producing request's manifest (ADR 0018). Each predicate is recomputed on the displayed values. Pair claims must name the two members of one flagged pair, and a draft must also claim every opposing signal for that pair. Every amount, date, relation and explanation is rendered by the server from fixed templates. A draft that doesn't match the schema ends the run `INCOMPLETE(model_malformed)`; any later check that fails ends it `INCOMPLETE(citation_invalid)`.
- **Fenced steps under the case locks.** The worker writes the draft in two short transactions, each taken in the consumer's own lock order (the requester's memberships, the tenant slot and investigation, the outbox fence), then the case's shared advisory lock and the case row `FOR SHARE`. The candidate is written `PENDING` only while the case's status, revision, build and version still match the run's binding. Publication happens in the transaction that finishes the investigation `DRAFTED`, after the same checks against the persisted binding. A rebuild, a head move or any decision, final or not, leaves the candidate private and the run `INCOMPLETE(case_changed)`.
- **Published only to the requester.** The app login reads only published drafts, and only for the requesting analyst. The run metadata and evidence registrations are worker-only.
- **One approval per live request.** A live run will need an approval bound to one exact request (tenant, case, run number, requester and prompt) and consumed once. Until that exists, every run closes `INCOMPLETE(agent_not_available)` with nothing spent.

## Consequences

- The model chooses what to claim, never the values or the words, so a wrong amount or an unsupported relation can't reach a draft. Whether its selection is useful is measured by the evaluation, not assumed.
- A draft over a changed case is never published, and a crash mid-run leaves no draft visible.
- Rejected: free-text claims with citations, a bounded free-text narrative with lexical filters, and a definer role for the case locks (the worker's existing grants suffice).
