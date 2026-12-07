# Domain contracts

These are the shared rules every part of the service builds on. They're **frozen**:
changing one is a reviewed decision, not a routine edit. Source: `src/spa/domain/`.

## Money

- **GBP only, exact.** `Money` holds a `Decimal` at 2 decimal places, rounded
  half-to-even (banker's rounding) when constructed from published data.
- **No floats, anywhere.** Building `Money` from a `float` or `bool` raises an error, and
  arithmetic is only defined between `Money` values.
- **Range:** every amount, **after rounding to the penny**, is below £1 trillion in
  magnitude, matching the `numeric(14,2)` columns (`999999999999.995` is rejected, since
  it rounds to £1 trillion). Out-of-range values, including sums and differences, raise a
  validation error, never a server error.
- **Context-independent:** rounding and arithmetic use their own decimal context, so a
  caller's decimal precision or rounding setting never changes a result.
- **Totals:** `total` adds exactly and checks only the final total, so the order of the
  amounts never matters; credits may cancel a large running total.
- **At an API boundary, input** is a JSON integer between ±999,999,999,999 or a string
  matching `^-?[0-9]{1,12}(\.[0-9]{1,2})?$`. A JSON number with a fraction is rejected (it
  would arrive as a float), and so is any amount with more than 2 decimal places:
  requests must be exact, not rounded. Exponents (`1e3`), underscores, `+`, spaces and
  non-ASCII digits are rejected. **Output** is always a string with exactly 2 decimal
  places. The published API schema states both forms. Python callers may also pass an
  existing `Money` or an exact `Decimal`.
- Negative amounts are credits. Zero is always `0.00`, never `-0.00`.

## Dates and time

| Kind | Type | Rule |
| --- | --- | --- |
| System timestamps | `datetime` | Timezone-aware **UTC**: a `datetime` or an ISO 8601 string with an offset. Naive, non-zero-offset and numeric (epoch) values are rejected; zero-offset zones are converted to UTC |
| Payment, invoice and Companies House dates | `date` | A `date` or a `YYYY-MM-DD` string only: no timestamps, epoch numbers or compact forms. Keep the source's meaning |
| Rule windows | calendar days | Counted in **Europe/London**; a UTC timestamp maps to its London date |

## Identifiers

- Persisted records use random UUIDs, typed per entity (`TenantId`, `SupplierId`, …).
- Typed IDs are a static distinction for the type checker, not runtime tenant
  authorization; tenant isolation is enforced by the database.
- Synthetic fixtures use **deterministic UUIDv5** IDs under a per-tenant namespace, so
  every test refers to the same records. Tenant slugs and record kinds can't contain `:`,
  so different fixtures never hash the same input. Supplier names are unique across the
  factory's fixture keys, and the same seed, tenant, start date and supplier count always
  produce the same dataset.

## State machines

A state change is allowed only if it appears below. **Bold** targets can only be set by a
person; the system can never release, reject or decide. Each machine accepts only its own
enum and a valid actor: a same-valued state from another machine, a raw string or an
unknown actor is rejected, and the tables can't be changed at runtime.

The tables say which moves exist. Who may make them (an authenticated, authorized
person), whether the evidence supports them, and the audit and compare-and-set record
are enforced by the use cases and the database, not by the tables alone.

### Invoice holds

| From | To |
| --- | --- |
| `CHECKS_PENDING` | `HELD`, `READY_FOR_REVIEW`, **`REJECTED`** |
| `HELD` | `READY_FOR_REVIEW`, `ESCALATED`, **`REJECTED`** |
| `READY_FOR_REVIEW` | **`RELEASED`**, **`REJECTED`**, `ESCALATED`, `HELD`, `CHECKS_PENDING` (evidence became stale or unavailable) |
| `ESCALATED` | `READY_FOR_REVIEW`, `HELD`, **`REJECTED`** |
| `RELEASED` | — (terminal) |
| `REJECTED` | — (terminal) |

### Review cases

| From | To |
| --- | --- |
| `CANDIDATE` | `REVIEW_REQUIRED`, `INCOMPLETE` |
| `INCOMPLETE` | `REVIEW_REQUIRED`, `SUPERSEDED` |
| `REVIEW_REQUIRED` | `INCOMPLETE`, `SUPERSEDED`, **`CONFIRMED_BY_HUMAN`**, **`DISMISSED_BY_HUMAN`** |
| `SUPERSEDED` | `REVIEW_REQUIRED`, `INCOMPLETE` (only if it lost its evidence; never once absorbed) |
| `CONFIRMED_BY_HUMAN`, `DISMISSED_BY_HUMAN` | — (terminal; new evidence opens a linked case) |

- A candidate is a detector lead, not a conclusion. Moving to `REVIEW_REQUIRED`
  (including out of `INCOMPLETE`) requires the evidence to be complete; `INCOMPLETE` is
  unresolved, never a clearance.
- A decision needs an authorized person and is final; a detector rerun never changes a
  decided case.
- Duplicate cases are created directly as `REVIEW_REQUIRED` or `INCOMPLETE` (the flags
  are already the candidates). Only the case build supersedes an open case: absorbed
  into another case (permanent) or left without evidence (it may return).
  `CANDIDATE` stays for other kinds of case.

### Investigations

| From | To |
| --- | --- |
| `NOT_REQUESTED` | `QUEUED` |
| `QUEUED` | `RUNNING`, `DEFERRED_BUDGET`, `DEFERRED_DISABLED` |
| `RUNNING` | `DRAFTED`, `INCOMPLETE`, `FAILED`, `DEFERRED_BUDGET`, `DEFERRED_DISABLED`, `QUEUED` (bounded retry) |
| `DRAFTED`, `INCOMPLETE`, `FAILED`, `DEFERRED_*` | `QUEUED` (re-request or resume) |

A case can always be decided by a person without an investigation draft, and a missing
draft doesn't mean the evidence is insufficient. Re-requesting a finished investigation
starts a new run; it never reuses a finished one.

## Boundary records

Validated, immutable records that reject unknown fields: `NormalizedPayment` (a
published payment in the common schema; a redacted supplier is `None`), `FlagRecord` (a
detector flag with at least one evidence ID and an exact score in [0, 1], given as an
integer or a plain decimal string; floats, booleans and non-finite values are rejected)
and `InvoiceRegistration` (a simulated invoice; `simulated` must be the boolean `true`,
not `1` or `"true"`). `FlagRecord` is the initial shape; persisted evaluation provenance
and evidence authorization are added with the detectors.
