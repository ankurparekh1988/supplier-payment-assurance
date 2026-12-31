# Anomaly rules: what they flag, what they can't evaluate, and planted results

Four fixed rules look at single payments: credits with no matching payment, payments to a
company after its dissolution date, unusually large amounts and payments out of a
supplier's usual cycle. They are frozen as `anom/1` (fingerprint `3afe4828df5a…`); a
change to any constant changes the fingerprint and the worker refuses to run.

**A flag is a review lead, not a finding.** An analyst records what they found: no issue,
credit cleared, recovery requested, or a query to the budget holder.

## The rules

| Rule | Applies to | Flags when |
| --- | --- | --- |
| Unmatched credit | A credit in the month | No payment of the same amount to the same supplier dated in the 31 days up to the credit, in any publication |
| Paid after dissolution | A payment to a company-form supplier | The payment is dated on or after the company's dissolution date |
| Unusual amount | A payment | It is at least 5 × the median of the supplier's earlier payments **and** at least £1,000.00 above it |
| Off-cycle payment | A payment of £500.00 or more | The supplier's median interval is at least 21 days and this payment came within a quarter of it |

History is the supplier's earlier positive payments dated in the 92 days before the
payment, counted only from months published by the month being checked. At least 4 are
needed.

## Coverage: a gap is never a clear result

A rule only says "clear" when every month it needs is loaded and resolved. Otherwise it
records a gap with its reason, and the payment is counted under "Not evaluated" on the
queue and shown as "Not evaluated: <reason>" on the case.

- A credit can match a payment published later and dated earlier. So the credit rule
  needs every month whose publication could hold that payment, up to 92 days after the
  credit. Until those months are published, a credit is `HISTORY_GAP`, not unmatched.
- The history rules need every month from 92 days before the payment to the month
  checked, so a backdated payment needs months before its own month.
- The company rule needs a company link and a completed profile check. Missing, blank or
  contradictory company status or dates, or a payment after the last check of a company
  that wasn't dissolved, are gaps.

## The amount threshold

The minimum is the larger of 5 × median and median + £1,000.00:

- at a median of £100.00 the minimum is £1,100.00 (the £1,000.00 margin binds);
- at a median of £300.00 the minimum is £1,500.00 (5 × median binds).

## Exposure and the two figures

A payment flagged as paid after dissolution has an exposure of its amount. If a credit of
the same amount cancels it, the case's exposure is £0.00. If the credit is contested,
ambiguous or not fully covered, the amount stays and the case says "credit unresolved".
The other rules have no exposure measure.

Example: £2,000.00 paid on 10/09 after dissolution, then a £-2,000.00 credit on 20/09.
The case shows £2,000.00 paid and £0.00 exposure.

The summary keeps two figures apart:

- **Potential duplicate exposure**, from duplicate cases;
- **Paid after dissolution (gross)**: the value of payments made after the supplier
  company's dissolution date, before any credit. In the example above it counts
  £2,000.00.

They may overlap and are never added. The second figure shows only when every month with
a current version has an anomaly run on current evidence; otherwise it shows a dash.

## One real month: Leeds, September 2026

The rules ran once over the one real month held locally (Leeds City Council spending,
September 2026, the same file as the [ingestion evidence](ingest-leeds-2026-09.md)), in a
disposable local database, on 2026-12-31. The run took 4 seconds and wrote no flags and
no cases. **Aggregates only.**

Only September is loaded, so every rule that needs other months reports a gap:

| Rule | Flagged | Clear | Not evaluated | Not applicable |
| --- | ---: | ---: | --- | ---: |
| Unmatched credit | 0 | 0 | 248 months missing | 17,164 |
| Paid after dissolution | 0 | 5,471 | 974 not linked to a company; 3 company dates unknown | 10,964 |
| Unusual amount | 0 | 0 | 17,164 months missing | 248 |
| Off-cycle payment | 0 | 0 | 5,019 months missing | 12,393 |

- 19,043 source rows; 17,412 resolved inputs (17,164 payments, 248 credits). The 1,631
  rows with a redacted supplier are not inputs.
- The 248 credits can't be called unmatched: a matching payment could be published in a
  later month.
- Of the 740 company links, 738 give usable dates and all their 5,471 payments are clear.
  Two companies' published profiles carry no incorporation date, so their 3 payments are
  "company dates unknown", not clear.
- Off-cycle doesn't apply to credits or payments under £500.00 (12,393 rows); the
  company rule doesn't apply to credits or suppliers that aren't companies (10,964).
- The post-dissolution figure is current at £0.00: every loaded month has a run on
  current evidence, and nothing was flagged.

## Planted results

One flag and one clear for each rule, and one case for each gap reason. Each is a small
synthetic set of rows for September 2026 under the Leeds publication policy, evaluated by
the real rule code with no database (`uv run python -m scripts.anomaly_planted`). A unit
test keeps this table equal to the script's output.

<!-- planted:start -->
| Rule | Planted | Expected | Result |
| --- | --- | --- | --- |
| `UNMATCHED_CREDIT` | -1,200.00 credit, no equal payment in any month | FLAGGED | FLAGGED |
| `UNMATCHED_CREDIT` | -1,200.00 credit; 1,200.00 dated 25/08 published in November | CLEAR | CLEAR |
| `POST_DISSOLUTION` | 500.00 paid 20/09; company dissolved 01/09 | FLAGGED | FLAGGED |
| `POST_DISSOLUTION` | 500.00 paid 20/09; company active, checked 31/12 | CLEAR | CLEAR |
| `UNUSUAL_AMOUNT` | 1,100.00 after four of 100.00 (minimum 1,100.00) | FLAGGED | FLAGGED |
| `UNUSUAL_AMOUNT` | 1,099.99 after four of 100.00 | CLEAR | CLEAR |
| `UNUSUAL_AMOUNT` | 1,500.00 after four of 300.00 (minimum 1,500.00) | FLAGGED | FLAGGED |
| `UNUSUAL_AMOUNT` | 1,499.99 after four of 300.00 | CLEAR | CLEAR |
| `OFF_CYCLE` | 500.00 on 09/09, 7 days into a 28-day cycle | FLAGGED | FLAGGED |
| `OFF_CYCLE` | 500.00 on 10/09, 8 days into a 28-day cycle | CLEAR | CLEAR |
| `UNMATCHED_CREDIT` | -100.00 credit published for September, dated 05/10 | GAP UNALIGNED | GAP UNALIGNED |
| `UNMATCHED_CREDIT` | -1,200.00 credit; November not yet published (later publication) | GAP HISTORY_GAP | GAP HISTORY_GAP |
| `UNUSUAL_AMOUNT` | 1,100.00 dated 20/06, published for September (backdated); March not published | GAP HISTORY_GAP | GAP HISTORY_GAP |
| `UNUSUAL_AMOUNT` | 1,100.00 after three earlier payments | GAP INSUFFICIENT_HISTORY | GAP INSUFFICIENT_HISTORY |
| `POST_DISSOLUTION` | 500.00 to a company-form supplier with no company link | GAP COMPANY_NOT_LINKED | GAP COMPANY_NOT_LINKED |
| `POST_DISSOLUTION` | 500.00; the link's profile check did not complete | GAP COMPANY_EVIDENCE_UNRELIABLE | GAP COMPANY_EVIDENCE_UNRELIABLE |
| `POST_DISSOLUTION` | 500.00; company status blank | GAP COMPANY_STATUS_UNKNOWN | GAP COMPANY_STATUS_UNKNOWN |
| `POST_DISSOLUTION` | 500.00; company dissolved with no dissolution date | GAP COMPANY_DATES_UNKNOWN | GAP COMPANY_DATES_UNKNOWN |
| `POST_DISSOLUTION` | 500.00 paid 20/09; company active when last checked 10/09 | GAP STATUS_AFTER_CHECK | GAP STATUS_AFTER_CHECK |
<!-- planted:end -->
