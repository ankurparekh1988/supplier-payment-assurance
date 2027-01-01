# Rules alone against rules plus a model: six Leeds months, frozen evaluation

A fixed-seed Isolation Forest was compared with the `anom/1` rules on the same incremental
capacity: the next 100 payments a reviewer would see after the rules' own flags. The
comparison ran once, locally, on Leeds City Council's published spending for April to
September 2026. **The result is unavailable**, so it supports neither adopting the model
nor a negative result. The rules stay as they are and nothing changes at runtime;
scikit-learn stays in the optional `ml` dependency group.

## Method (frozen before any fit)

- **Labels.** Real payments are unlabelled and never count as negatives. Each split gets
  labelled synthetic rows planted on its own suppliers: 50 positives of a pattern family
  that appears in no other split, and 50 difficult negatives (payments on cycle, and
  month-end payments on the supplier's usual day).

  | Split | Month | Positives planted |
  | --- | --- | --- |
  | Development (fit) | July | 50 amount spikes, 2.5 to 4.9 × the supplier's median: below the rule's 5 × |
  | Validation (grid choice) | August | 50 early repeats, between a quarter and half of the supplier's cycle |
  | Test (scored once) | September | 25 bursts (three payments in seven days) and 25 payments on an unusual day of the month |

- **Separation.** Suppliers are split into three disjoint, hash-allocated thirds of about
  5,500 each. Features read only each payment's own supplier's earlier history, as
  published by that month (`feat/1`: amount against the 92-day history, days since the
  previous payment, payments in the prior 30 days, day of month, history length).
- **Record.** The spec, the allocation and every planted row are written and hashed
  before any fit. The run refuses a record or data that differ from the recorded hashes.
- **Queues.** Both approaches take 100 payments from the same eligible population:
  scoreable September payments of test suppliers that `anom/1` does not already flag.
  The rules take the largest amounts and the model takes its highest scores.
- **Measures and adoption.** Planted recall at 100 and planted precision at 100, with a
  stratified paired bootstrap (2,000 resamples, fixed seed). Adoption needs all three:
  a recall gain of at least 0.10, a lower interval bound on the recall difference above 0,
  and a precision drop of no more than 0.05. If the measures can't be computed, the
  result is unavailable, not negative.

## Eligibility (before any fit)

Six months were loaded: 139,160 payments to 16,434 suppliers, each month with one current
resolved version. The comparison read the 127,417 rows that a current resolved version
holds, which are the rows duplicate detection reads.

| Split | Source rows | Resolved rows (own third) | Date-covered | Scoreable | Flagged by `anom/1` | Eligible real rows | Floor | Eligible planted (+ / −) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Development | 23,031 | 8,759 | 3,224 | 2,763 | 143 | 2,620 | 1,000 | 48 / 50 |
| Validation | 21,637 | 5,621 | 5,163 | 4,113 | 219 | 3,894 | 100 | 50 / 50 |
| Test | 19,043 | 5,043 | 4,922 | 3,744 | 191 | 3,553 | 100 | 50 / 49 |

Every floor was met. `anom/1` flagged 2 of the 50 development positives (coverage 0.04),
and none of the validation or test positives. Flagged rows sit outside the 100 for both
approaches.

## Result

| | Rules alone | Rules plus model |
| --- | --- | --- |
| Validation recall at 100, each of the four grid settings (100 or 300 trees × 256 or 2,048 rows per tree) | not applicable | 0.00 |
| Development check: amount spikes in the model's 100 | not applicable | 15 of 48 (0.31) |
| Test: bursts in the 100 | 2 of 25 (0.08) | 0 of 25 |
| Test: unusual-day payments in the 100 | 3 of 25 (0.12) | 0 of 25 |
| Test: planted recall at 100 | 0.10 | 0.00 |
| Test: planted precision at 100 | 0.625 (5 positives and 3 negatives among the 8 planted rows in its 100) | **unavailable**: no planted row of either label in the model's 100 |

- **Decision: UNAVAILABLE (unavailable precision).** The model's 100 September payments
  were all real, unlabelled rows. Its precision has no denominator, so the paired
  comparison and the bootstrap were not computed. The rules' precision was computed
  separately, from the same frozen data and the amount ranking alone.
- **What it shows.** On real Leeds data, the model's highest scores went to real payments
  rather than to the planted patterns. This is consistent across the splits: no early
  repeats in validation, and under a third of the amount spikes it was fitted on. Whether
  those real payments merit review is not measured, because unlabelled rows are never
  counted either way.
- **Reproducibility.** A second fit with the same parameters gave the same model hash and
  identical test scores.

## Correction after the run

In the run above, each split's real payments were featured, checked by the rules and
counted together with that split's planted rows. A plant could therefore add to a later
real payment's history, and the model was fitted on a development window that included
98 planted rows. The code now does the real payments first, with no plants: their
eligibility, history, rule flags and the training window never depend on a planted row.
Plants are then scored over the real rows and their own split's plants, so a burst keeps
its companions, and the labelled ones join the same population for both queues. When
precision is unavailable, the report also keeps both queues' results.

Recomputed on the same frozen record, without fitting or scoring anything:

| Split | Eligible real rows (run above) | Eligible real rows (corrected) | Floor | Real payments whose features a plant changed | Scoreable only because of a plant |
| --- | --- | --- | --- | --- | --- |
| Development | 2,620 | 2,615 | 1,000 | 128 | 4 |
| Validation | 3,894 | 3,892 | 100 | 156 | 3 |
| Test | 3,553 | 3,552 | 100 | 35 | 2 |

Every floor still holds. The result above stands as recorded for that run. It was not
re-scored, because its September test payments have already been seen: a new
measurement needs a new frozen record whose test month hasn't been looked at.

## Versions

| Item | Value |
| --- | --- |
| Rules | `anom/1`, fingerprint `3afe4828df5acec479027862477f5c34aab20c7ecd42ad4d7c90dd90bf440804` |
| Features | `feat/1` |
| Spec | `frozen/1` ([`tests/fixtures/anomaly/frozen/spec.json`](../../tests/fixtures/anomaly/frozen/spec.json)) |
| Frozen record | SHA-256 `56e408a021584c29f3130be7eefd2e5ff379cbe00acf726df0c11b9bfccdb7d4` |
| Data | SHA-256 `adc5e22fa3ce35a1362cb33e59902db50603d73d95ced210b23e15c68244e3e3` |
| Model | SHA-256 `f19a52908bfb0c5a04ba9652d064d021c0a8a6830efbdad22dea3e85e195e5f5` (seed 20260701, 100 trees, 256 rows per tree) |
| scikit-learn | 1.10.0 |

## Limits

- The labels are synthetic patterns planted into real data. A result on them says
  nothing about real irregular payments, and a flag is a review lead, not a finding.
- Payments after a company's dissolution were not evaluated, because the exported data
  carries no company evidence.
- One council and six months. Rerunning means freezing a new record, with a new hash,
  before any fit.

## Reproducing it

With a local database holding the six months:

```bash
uv run python -m scripts.anomaly_export --tenant <tenant id> --first 2026-04 --last 2026-09 --out captures/anomaly/data
uv run --group ml python -m spa.ml freeze --data captures/anomaly/data --spec tests/fixtures/anomaly/frozen/spec.json --out captures/anomaly/frozen
uv run --group ml python -m spa.ml eligibility --data captures/anomaly/data --frozen captures/anomaly/frozen --expect <hash> --report captures/anomaly/eligibility.json
uv run --group ml python -m spa.ml evaluate --data captures/anomaly/data --frozen captures/anomaly/frozen --expect <hash> --report captures/anomaly/report.json
```
