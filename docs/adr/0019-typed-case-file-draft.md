# ADR 0019: A typed case-file draft, rendered by the server

**Status:** Accepted design; fake by default. Earlier versions reached real model calls in hosted runs, but no live draft has been accepted; the current one (`draft/3`, prompts `/5`) is tested offline only. Amended 28 December 2026: the server derives what each claim cites, and one setting replaces the approval per request.

## Context

An AI draft of a duplicate-case investigation is useful only if an analyst can check it line by line. A citation next to free text doesn't make the text true: "the later payment was nine thousand pounds" can sit beside a correct reference to the right payment. A draft is also written by a worker that can lose its lease, while analysts keep deciding the case, so a draft can go out of date before anyone reads it.

## Decision

- **Typed claims, server sentences.** The model returns `draft/3`: an assessment, claims over closed predicates (`same_gross`, `different_source_period`, `flagged_pair` and so on) that name issued refs, and closed codes for reasoning, missing information, next steps and limitations. No field holds free text. The fields a claim rests on follow from its predicate, so the server derives them and the model never names one. The last live draft was refused because it named something the model hadn't been shown. A field the schema offered but the facts never show is one possible cause; the draft isn't kept, so the exact cause is unproven.
- **The server checks and renders everything.** Each claim's source and visibility are checked against the sealed evidence and the producing request's manifest (ADR 0018). Each predicate is recomputed on the displayed values. Pair claims must name the two members of one flagged pair, and a draft must also claim every opposing signal for that pair. Every amount, date, relation and explanation is rendered by the server from fixed templates. A draft that doesn't match the schema ends the run `INCOMPLETE(model_malformed)`; any later check that fails ends it `INCOMPLETE(citation_invalid)`.
- **Fenced steps under the case locks.** The worker writes the draft in two short transactions, each taken in the consumer's own lock order (the requester's memberships, the tenant slot and investigation, the outbox fence), then the case's shared advisory lock and the case row `FOR SHARE`. The candidate is written `PENDING` only while the case's status, revision, build and version still match the run's binding. Publication happens in the transaction that finishes the investigation `DRAFTED`, after the same checks against the persisted binding. A rebuild, a head move or any decision, final or not, leaves the candidate private and the run `INCOMPLETE(case_changed)`.
- **Published only to the requester.** The app login reads only published drafts, and only for the requesting analyst. The run metadata and evidence registrations are worker-only.
- **One setting for live AI, one switch for spending.** `SPA_AI_MODE=azure` lets the worker call live AI; it is `fake` unless set, and stays set between runs. The spend ledger's month switch is then the only on/off control. The worker checks it when it claims a request, not when the request is made: a request still `QUEUED` is pending, and runs if the month is enabled before the worker reaches it. Only `DEFERRED_DISABLED` means it ended without a run. Four things bound what an enabled month can do: the monthly cap, four runs a day, the worst-case cost of one run, and the rule that only synthetic or open-licensed data is sent (ADR 0020). Each request still starts at most once, under a digest of its tenant, case, run number, requester and prompt.
  - **Rejected:** the first design, a separate approval of each request by its digest. Every run needed a deployment before and after it, and the ledger already enforced the limits that mattered.

## Consequences

- Enabling a month covers every eligible request, including any already queued, from any analyst who may make one, within those limits. Pending requests are accounted for before enabling.
- The model chooses what to claim, never the values or the words, so a wrong amount or an unsupported relation can't reach a draft. Whether its selection is useful is measured by the evaluation, not assumed.
- A draft over a changed case is never published, and a crash mid-run leaves no draft visible.
- Rejected: free-text claims with citations, a bounded free-text narrative with lexical filters, and a definer role for the case locks (the worker's existing grants suffice).
