# Rules alone against rules plus a model: six Leeds months, frozen evaluation

A fixed-seed Isolation Forest was compared with the `anom/1` rules on the same incremental
capacity: the next 100 payments a reviewer would see after the rules' own flags. The
comparison ran once, locally, on Leeds City Council's published spending for April to
September 2026.

**The formal decision was unavailable, because labelled precision was undefined. Recall
was 0 of 50 for the model against 5 of 50 for the rules.** The features described timing
in absolute terms, so they could not represent anomalies that are unusual only for the
supplier concerned. That is the main limitation found, and the likely explanation for
the result. The rules stay as they are and nothing changes at runtime; scikit-learn
stays in the optional `ml` dependency group.

## Method (frozen before any fit)

The method as run. The [next experiment](#changes-for-the-next-experiment) changes the
features, the model configuration and one adoption criterion.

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
| Test: planted recall at 100 | 0.10 (5 of 50) | 0.00 (0 of 50) |
| Test: expected recall of a random 100 (100 ÷ 3,652 eligible) | 0.027 | 0.027 |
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

## Why the model missed the patterns

Three of the four planted families break a supplier's own rhythm: an early repeat, a
burst, a payment on an unusual day. `feat/1` describes timing in absolute terms: the
day of the month, the days since the previous payment and the payments in the prior 30
days. An Isolation Forest scores points that are rare across the whole population. Day 14,
or a gap of 10 days, is common across Leeds suppliers even when it is unusual for one of
them, so those patterns looked ordinary to the model. Only the amount was relative to the
supplier, and amount spikes were the only family it partly found (15 of 48 in
development). The raw history length and prior-30-day count also made high-volume
suppliers look isolated, which drew real payments into its 100.

So the test measured the features more than the method. Rerunning with `feat/1` would
very likely give zero recall again.

## Correction after the run

In the run above, each split's real payments were featured, checked by the rules and
counted together with that split's planted rows. A plant could therefore add to a later
real payment's history, and the model was fitted on a development window that included
98 planted rows. The code now does the real payments first, with no plants: their
eligibility, history, rule flags and the training window never depend on a planted row.
Plants are then scored over the real rows and their own split's plants, so a burst keeps
its companions, and the labelled ones join the same population for both queues. The
report keeps both queues' results; from the next experiment on, an undefined precision
no longer stops the comparison.

Recomputed on the same frozen record, without fitting or scoring anything:

| Split | Eligible real rows (run above) | Eligible real rows (corrected) | Floor | Real payments whose features a plant changed | Scoreable only because of a plant |
| --- | --- | --- | --- | --- | --- |
| Development | 2,620 | 2,615 | 1,000 | 128 | 4 |
| Validation | 3,894 | 3,892 | 100 | 156 | 3 |
| Test | 3,553 | 3,552 | 100 | 35 | 2 |

Every floor still holds. The result above stands as recorded for that run. It was not
re-scored, because its September test payments have already been seen: a new
measurement needs a new frozen record whose test month hasn't been looked at.

## Changes for the next experiment

These apply to a new frozen record with an unseen test month. They do not change the
decision above, and no improvement is claimed until it is measured.

- **Features `feat/2`.** Each one is relative to the supplier's own past-only history.
  Timing reads the history's distinct payment dates, so a batch paid on one day counts as
  one date:
  - the log-amount z-score, unchanged;
  - the gap ratio: `log1p` of the days since the latest payment date over the median
    interval between consecutive distinct dates, or over 1 day when there are fewer than
    two;
  - the day distance: days from this payment's day of month to the nearest history day,
    around a 31-day cycle (the 31st and the 2nd are 2 days apart);
  - the burst ratio: `log1p` of the distinct dates in the 7 days before it over the count
    expected from the distinct dates, × 7 ÷ 92;
  - the log of the history length, in payments.
- **Unusual-day planting.** A planted unusual day is at least 4 days from every history
  day, measured around the same 31-day cycle as the feature. The first run measured it
  without wrapping, so a day near the month start could count as unusual next to a
  history on the 31st. The other families are unchanged.
- **One model, no grid.** 100 trees, 256 rows per tree, seed 20260701, fixed in the spec
  (`frozen/2`). Validation recall is reported as a sanity check and selects nothing; all
  four grid settings scored 0.00 above, so the choice carried no information.
- **Adoption.** The precision criterion is replaced by a count that is always defined:
  the model's 100 may hold no more than two planted hard negatives beyond the rules' 100.
  Sparse labels can leave precision at 100 undefined: with 99 labelled payments among
  3,652 eligible, a uniform random 100 drawn without replacement selects none about 6.16%
  of the time, and the first run's model selected none. The recall gain of at least 0.10
  and the lower bound above 0 are unchanged. Labelled precision is still reported where
  it is defined.
- **Random baseline.** Each reported comparison shows the expected recall of a random 100
  from its own eligible population.

## Versions

| Item | Value |
| --- | --- |
| Rules | `anom/1`, fingerprint `3afe4828df5acec479027862477f5c34aab20c7ecd42ad4d7c90dd90bf440804` |
| Features | `feat/1` |
| Spec | `frozen/1` ([`spec.json` at `ab998b3`](https://github.com/ankurparekh1988/supplier-payment-assurance/blob/ab998b36bab267110e24f1a12039de53f17c637a/tests/fixtures/anomaly/frozen/spec.json)) |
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

The run above used the code at `ab998b36bab267110e24f1a12039de53f17c637a`, before the
correction after the run. Current code reads `frozen/2` specs only and refuses a
`frozen/1` spec. With that commit checked out and a local database holding the six
months:

```bash
uv run python -m scripts.anomaly_export --tenant <tenant id> --first 2026-04 --last 2026-09 --out captures/anomaly/data
uv run --group ml python -m spa.ml freeze --data captures/anomaly/data --spec tests/fixtures/anomaly/frozen/spec.json --out captures/anomaly/frozen
uv run --group ml python -m spa.ml eligibility --data captures/anomaly/data --frozen captures/anomaly/frozen --expect <hash> --report captures/anomaly/eligibility.json
uv run --group ml python -m spa.ml evaluate --data captures/anomaly/data --frozen captures/anomaly/frozen --expect <hash> --report captures/anomaly/report.json
```
