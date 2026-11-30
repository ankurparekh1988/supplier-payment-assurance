# Domain contracts

These are the shared rules every part of the service builds on. They're **frozen**:
changing one is a reviewed decision, not a routine edit. Source: `src/spa/domain/`.

## Money

- **GBP only, exact.** `Money` holds a `Decimal` at 2 decimal places, rounded
  half-to-even (banker's rounding) when constructed from published data.
- **No floats, anywhere.** Building `Money` from a `float` or `bool` raises an error, and
  arithmetic is only defined between `Money` values.
- **At an API boundary,** amounts are JSON **strings or integers**. A JSON number with a
  fraction is rejected (it would arrive as a float), and so is any amount with more than
  2 decimal places: requests must be exact, not rounded.
- **Range:** amounts must be below £1 trillion in magnitude, matching the `numeric(14,2)`
  columns; anything larger is a validation error, never a server error.
- **Boundary string format:** `-?[0-9]+(\.[0-9]{1,2})?` exactly, as published in the API
  schema. Exponents (`1e3`), underscores, `+`, surrounding spaces and non-ASCII digits are
  rejected.
- Negative amounts are credits. Zero is always `0.00`, never `-0.00`.

## Dates and time

| Kind | Type | Rule |
| --- | --- | --- |
| System timestamps | `datetime` | Timezone-aware **UTC**; naive or non-zero-offset values are rejected, and zero-offset zones are converted to UTC |
| Payment, invoice and Companies House dates | `date` | Keep the source's meaning; never converted from a timestamp |
| Rule windows | calendar days | Counted in **Europe/London**; a UTC timestamp maps to its London date |

## Identifiers

- Persisted records use random UUIDs, typed per entity (`TenantId`, `SupplierId`, …).
- Synthetic fixtures use **deterministic UUIDv5** IDs under a per-tenant namespace, so
  every test refers to the same records and tenants can't collide. Tenant slugs and record
  kinds can't contain `:`, so two different fixtures can never share an ID.

## State machines

A state change is allowed only if it appears below. **Bold** targets can only be set by a
person; the system can never release, reject or decide.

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
| `INCOMPLETE` | `REVIEW_REQUIRED` |
| `REVIEW_REQUIRED` | `INCOMPLETE`, **`CONFIRMED_BY_HUMAN`**, **`DISMISSED_BY_HUMAN`** |
| `CONFIRMED_BY_HUMAN`, `DISMISSED_BY_HUMAN` | — (terminal; new evidence opens a linked case) |

### Investigations

| From | To |
| --- | --- |
| `NOT_REQUESTED` | `QUEUED` |
| `QUEUED` | `RUNNING`, `DEFERRED_BUDGET`, `DEFERRED_DISABLED` |
| `RUNNING` | `DRAFTED`, `INCOMPLETE`, `FAILED`, `DEFERRED_BUDGET`, `DEFERRED_DISABLED`, `QUEUED` (bounded retry) |
| `DRAFTED`, `INCOMPLETE`, `FAILED`, `DEFERRED_*` | `QUEUED` (re-request or resume) |

A case can always be decided by a person without an investigation draft.

## Boundary records

Validated, immutable records that reject unknown fields: `NormalizedPayment` (a
published payment in the common schema; a redacted supplier is `None`), `FlagRecord` (a
detector flag with at least one evidence ID and an exact score in [0, 1]; floats are
rejected, as for money) and
`InvoiceRegistration` (a simulated invoice; `simulated` must be `true`).
