# ADR 0016: Global Standard for generated demo data only

**Status:** Superseded by [ADR 0020](0020-model-input-synthetic-or-open-licensed-published-data.md), which keeps this deployment and widens what it may be sent.

## Context

ADR 0006 chose one chat model processed in the UK. In UK South, the pay-per-token models offered on regional Standard are GPT-4.1 mini and GPT-4o 2024-11-20, both due to retire on 14 April 2027. GPT-4.1 mini is deprecated, and Azure lets a subscription deploy a deprecated version only if it has deployed that version before, deleted deployments included; whether this subscription qualifies is unconfirmed. For GPT-5.4 mini (`2026-03-17`), Global Standard is its only synchronous pay-per-token deployment type in UK South; the batch and provisioned-throughput types don't fit an interactive agent on a pay-per-use budget. Global Standard may process prompts and responses in any Azure geography where the model is deployed. GPT-5.4 mini is scheduled to retire on 21 September 2027.

## Decision

- One chat deployment: GPT-5.4 mini `2026-03-17`, Global Standard, in a UK South resource. Model, version, SKU and rate are pinned together in Terraform, with no fallback, router or second deployment.
- It may be sent only generated payment data and fixed demo questions, on every turn: the question, every tool result and every follow-up. Real, mixed or unverified content is to be refused before anything is sent or reserved, in local runs too. That check is built and tested offline; no chat request is allowed yet.
- Embeddings (`text-embedding-3-large`) use regional Standard in UK South, processed within the UK geography (Microsoft may process across regions in that geography). The Content Safety and Language services are F0 resources in UK South.
- The same deployment is the evaluation judge, for frozen generated evaluation cases only.

## Consequences

- Inference may run outside the UK. Microsoft keeps covered data at rest in the resource's designated geography (the UK); this project makes no other claim about where prompts, responses or logs are processed or kept.
- Real council records stay out of this inference path. Using real-derived evidence later needs its own decision: a reviewed, minimized form, or a regional model.
- Each run's money ceiling rises from about US$0.041 to US$0.072 at the same token limits (price version `v2`).
- This replaces ADR 0006's "UK-processed" for the chat model only; its single model, no routing and limited judge stand.
- Task quality on payment cases is unmeasured.
