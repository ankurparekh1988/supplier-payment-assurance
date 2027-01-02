# ADR 0005: PostgreSQL retrieval over plain arrays

**Status:** Accepted; implemented. The held-out measurement needs the live index and hasn't run yet, so keyword retrieval is the shipped default.

## Context

An investigation should say which payment procedure applied to the payment it's about, in the version in force on the payment's date, without the model ever seeing another council's rules or a clause that wasn't in force.

The corpus is small. Camden's Financial Standing Orders (Part 47) and Contract Standing Orders (Part 48), both versions of 23 November 2026, give 119 clauses. A synthetic two-version rulebook adds 20 more, so the current total is 139 clauses. The benchmark adds 62 frozen questions, and the agent's six topics each have a fixed query. Everything to embed comes to about 59 KB of text: seven embeddings calls of at most 32 texts, so each response stays under the 1 MiB response limit.

The first design named pgvector with an HNSW index. That needs the extension installed in the database and permission to install it, which is an infrastructure change for every environment. Nothing at this size needs an approximate index.

## Decision

- **Storage.** Rulebooks are shared reference data, like the sanctions list: insert-only tables with no tenant column. Each version records the hash of the file it was loaded from and the date it takes effect. A version's end is the next version's start, so two versions never overlap.
- **Embeddings.** Plain `real[]` arrays. A check constraint requires the configured 1,024 dimensions, no nulls, and a finite, non-zero norm, so a malformed vector can't be stored. No extension, index, extra privilege or Terraform change.
- **Eligibility before ranking.** The agent reads a barrier view over its pinned case's payments. Each payment sees only the rulebook for its own source and class, in the version in force on its payment date, inside its own tenant's case. A synthetic rulebook can never serve a published payment, and a published one can never serve a synthetic payment. Ranking runs only over those rows.
- **Ranking.** Keyword ranking is PostgreSQL full-text search: `ts_rank` over heading (weight A) and text (weight B), matching any of the query's English lexemes. Hybrid ranking fuses that with exact cosine similarity, computed in SQL over the eligible rows, by reciprocal rank fusion. Each ranker contributes its top 50. One statement serves both the agent's lookup and the benchmark.
- **Measurement.** 62 frozen, labelled questions on the Camden rules, split by a hash of each id: 24 for development and 38 held out. Hybrid's fusion constant is tuned on development only, from 10, 30 and 60. The primary measure is held-out hit rate at 5, with mean reciprocal rank second. Hybrid ships only if its held-out hits at 5 are strictly higher than keyword's. A tie or a loss keeps keyword. Latency is reported with quality.
- **The model sees no clause text.** The lookup takes a closed topic code and a payment reference. The model sees each found rule only as a reference, a version number and dates. The server renders the clause from the stored row, labelled synthetic or published, with its licence and attribution. When nothing applies, the draft states that no authorised procedure rule applies, and rests on the payment facts alone.

## Consequences

- There is no separate search service and no extension to install or upgrade. Exact cosine over 139 clauses needs no index.
- Exact similarity is a sequential scan of the eligible rows. That's trivial at this size, but grows linearly. If measured latency or corpus growth makes the scan matter, pgvector is the natural next step. Its vector type takes the same arrays, and adding it would change storage and the similarity expression, not eligibility or measurement.
- Retrieval quality is measured, not assumed, and a method that doesn't earn its place doesn't ship.
- A council's own rules reach its payments only once its rules are cleared for reuse and its payment source is onboarded. Until then its investigations state the gap.
