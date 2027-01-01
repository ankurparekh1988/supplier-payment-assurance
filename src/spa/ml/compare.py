"""Rules alone against rules plus model, on the same incremental capacity (SPA-35).

Both approaches keep every ``anom/1`` flag; each then picks the next K = 100 payments from
the same eligible population, by amount or by Isolation Forest score. Planted recall at K
is compared with a paired, label-stratified bootstrap, and the model is adopted only if
all three criteria hold: the recall gain, its lower bound, and no more than two extra
planted hard negatives in its K. Labelled precision is reported where defined, but it no
longer decides. An unavailable comparison supports neither adoption nor a negative
result. ``report.json`` is the record; MLflow logging is best effort and never a gate.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import numpy as np
import sklearn

from spa.domain import anomalies as anom
from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.ml import data as data_dir
from spa.ml import frozen, model, planted
from spa.ml.planted import Label, Plant, Split

K: Final = 100
RECALL_GAIN: Final = Fraction(1, 10)
HARD_NEGATIVE_MARGIN: Final = 2
RESAMPLES: Final = 2000
BOOTSTRAP_SEED: Final = 20261231
MIN_DEVELOPMENT: Final = 1000
"""Frozen (D4): K, +0.10, lower bound > 0, 2,000 resamples, and the stop thresholds. The
hard-negative margin replaces the -0.05 precision criterion for experiments after the
first. Sparse labels can leave labelled precision at K undefined: with 99 labelled among
3,652 eligible, a uniform random 100 drawn without replacement selects none about 6.16%
of the time, and the first run's model selected none."""


@dataclass(frozen=True, slots=True)
class Interval:
    """A percentile interval.

    Attributes:
        low (float): 2.5th percentile.
        high (float): 97.5th percentile.
    """

    low: float
    high: float


@dataclass(frozen=True, slots=True)
class Measures:
    """One queue's measures.

    Attributes:
        recall (Fraction | None): Planted positives in K over eligible planted positives.
        precision (Fraction | None): Planted positives in K over labelled items in K.
        unlabelled (int): Unlabelled payments in K; never counted as negatives.
        positives_in_k (int): Planted positives in K.
        labelled_in_k (int): Labelled items in K.
    """

    recall: Fraction | None
    precision: Fraction | None
    unlabelled: int
    positives_in_k: int
    labelled_in_k: int

    @property
    def negatives_in_k(self) -> int:
        """Planted hard negatives in K.

        Returns:
            int: Labelled items in K that are not positives.
        """
        return self.labelled_in_k - self.positives_in_k


@dataclass(frozen=True, slots=True)
class Bootstrap:
    """The paired bootstrap.

    Attributes:
        recall (Interval): Of the recall difference, model minus rules.
        precision (Interval | None): Of the precision difference, over usable resamples.
        precision_skipped (int): Resamples where a queue selected no labelled item.
    """

    recall: Interval
    precision: Interval | None
    precision_skipped: int


@dataclass(frozen=True, slots=True)
class Comparison:
    """An available comparison.

    Attributes:
        rules (Measures): Rules alone, by amount.
        model (Measures): Rules plus model, by score.
        d_recall (Fraction): Model minus rules.
        d_precision (Fraction | None): Model minus rules; None when either is undefined.
        bootstrap (Bootstrap): The intervals.
        eligible (int): The eligible population.
        positives (int): Eligible planted positives.
        negatives (int): Eligible labelled negatives.
    """

    rules: Measures
    model: Measures
    d_recall: Fraction
    d_precision: Fraction | None
    bootstrap: Bootstrap
    eligible: int
    positives: int
    negatives: int


@dataclass(frozen=True, slots=True)
class Unavailable:
    """No comparison: neither adoption nor a negative result.

    Attributes:
        reason (str): Why.
    """

    reason: str


# --- Population and queues ---------------------------------------------------------------


def eligible(
    targets: Sequence[UUID],
    features: Mapping[UUID, feat.Features | feat.Unscored],
    flags: set[UUID],
    exclude: set[UUID],
) -> list[UUID]:
    """Return the split's eligible population.

    Args:
        targets (Sequence[UUID]): The split's targets (its month and third), canonical order.
        features (Mapping[UUID, feat.Features | feat.Unscored]): The month's features.
        flags (set[UUID]): Payments ``anom/1`` flags.
        exclude (set[UUID]): Planted rows that are not labelled items.

    Returns:
        list[UUID]: The targets that are scoreable, unflagged and not excluded, in order.
    """
    return [
        k
        for k in targets
        if isinstance(features.get(k), feat.Features) and k not in flags and k not in exclude
    ]


def common_coverage(labels: Mapping[UUID, Plant], flags: set[UUID]) -> Fraction | None:
    """Return planted positives flagged by ``anom/1`` over all planted positives.

    Args:
        labels (Mapping[UUID, Plant]): The split's labels.
        flags (set[UUID]): Flagged payments.

    Returns:
        Fraction | None: None with no planted positive.
    """
    positives = [k for k, p in labels.items() if p.label is Label.POSITIVE]
    if not positives:
        return None
    return Fraction(sum(1 for k in positives if k in flags), len(positives))


def amount_queue(pool: Sequence[UUID], rows: Mapping[UUID, dup.Row], k: int = K) -> list[UUID]:
    """Rules alone: the next K by amount, ties in canonical order.

    Args:
        pool (Sequence[UUID]): The eligible population.
        rows (Mapping[UUID, dup.Row]): Rows by id.
        k (int): Capacity.

    Returns:
        list[UUID]: The queue.
    """
    return sorted(pool, key=lambda x: (-rows[x].amount, rows[x].order))[:k]


def score_queue(
    pool: Sequence[UUID],
    scores: Mapping[UUID, float],
    rows: Mapping[UUID, dup.Row],
    k: int = K,
) -> list[UUID]:
    """Rules plus model: the next K by score, ties in canonical order.

    Args:
        pool (Sequence[UUID]): The eligible population.
        scores (Mapping[UUID, float]): Model scores.
        rows (Mapping[UUID, dup.Row]): Rows by id.
        k (int): Capacity.

    Returns:
        list[UUID]: The queue.
    """
    return sorted(pool, key=lambda x: (-scores[x], rows[x].order))[:k]


# --- Measures ----------------------------------------------------------------------------


def random_recall(population: int, k: int = K) -> Fraction | None:
    """Return the recall a random K from the population is expected to reach.

    Args:
        population (int): The eligible population.
        k (int): Capacity.

    Returns:
        Fraction | None: K over the population, at most 1; None for an empty population.
    """
    return Fraction(min(k, population), population) if population else None


def _labelled(labels: Mapping[UUID, Plant], pool: Sequence[UUID]) -> dict[UUID, Label]:
    keep = (Label.POSITIVE, Label.NEGATIVE)
    return {k: labels[k].label for k in pool if k in labels and labels[k].label in keep}


def measure(queue: Sequence[UUID], pool: Sequence[UUID], labels: Mapping[UUID, Plant]) -> Measures:
    """Measure one queue.

    Args:
        queue (Sequence[UUID]): The queue.
        pool (Sequence[UUID]): The eligible population it was drawn from.
        labels (Mapping[UUID, Plant]): Planted labels.

    Returns:
        Measures: Recall, precision and the unlabelled count.
    """
    known = _labelled(labels, pool)
    positives = sum(1 for v in known.values() if v is Label.POSITIVE)
    in_k = [known[k] for k in queue if k in known]
    hits = sum(1 for v in in_k if v is Label.POSITIVE)
    return Measures(
        recall=Fraction(hits, positives) if positives else None,
        precision=Fraction(hits, len(in_k)) if in_k else None,
        unlabelled=len(queue) - len(in_k),
        positives_in_k=hits,
        labelled_in_k=len(in_k),
    )


def family_recall(
    queue: Sequence[UUID], pool: Sequence[UUID], labels: Mapping[UUID, Plant]
) -> dict[str, Fraction | None]:
    """Return recall per planted positive family.

    Args:
        queue (Sequence[UUID]): The queue.
        pool (Sequence[UUID]): The eligible population.
        labels (Mapping[UUID, Plant]): Planted labels.

    Returns:
        dict[str, Fraction | None]: Per family, None when none is eligible.
    """
    families = sorted({p.family for p in labels.values() if p.label is Label.POSITIVE})
    chosen, members = set(queue), set(pool)
    out: dict[str, Fraction | None] = {}
    for name in families:
        mine = [
            k
            for k, p in labels.items()
            if p.label is Label.POSITIVE and p.family == name and k in members
        ]
        out[name] = Fraction(sum(1 for k in mine if k in chosen), len(mine)) if mine else None
    return out


def stratified_draws(
    rng: np.random.Generator, positives: int, negatives: int, resamples: int
) -> tuple[np.ndarray, np.ndarray]:
    """Draw resample indices, positives and negatives separately so their counts hold.

    Args:
        rng (np.random.Generator): Seeded generator.
        positives (int): Eligible planted positives.
        negatives (int): Eligible labelled negatives.
        resamples (int): Resamples.

    Returns:
        tuple: Index arrays of shape (resamples, positives) and (resamples, negatives).
    """

    def draw(n: int) -> np.ndarray:
        if n == 0:
            return np.zeros((resamples, 0), dtype=np.int64)
        return rng.integers(0, n, size=(resamples, n))

    return draw(positives), draw(negatives)


def _interval(values: np.ndarray) -> Interval:
    return Interval(float(np.percentile(values, 2.5)), float(np.percentile(values, 97.5)))


def bootstrap(
    rules: Sequence[UUID],
    scored: Sequence[UUID],
    pool: Sequence[UUID],
    labels: Mapping[UUID, Plant],
    seed: int = BOOTSTRAP_SEED,
    resamples: int = RESAMPLES,
) -> Bootstrap:
    """Paired bootstrap over the eligible labelled items, queue membership fixed.

    Args:
        rules (Sequence[UUID]): The rules-alone queue.
        scored (Sequence[UUID]): The rules-plus-model queue.
        pool (Sequence[UUID]): The eligible population.
        labels (Mapping[UUID, Plant]): Planted labels.
        seed (int): Generator seed.
        resamples (int): Resamples.

    Returns:
        Bootstrap: Intervals and the skipped precision count.

    Raises:
        ValueError: No eligible planted positive.
    """
    known = _labelled(labels, pool)
    pos = [k for k in pool if known.get(k) is Label.POSITIVE]
    neg = [k for k in pool if known.get(k) is Label.NEGATIVE]
    if not pos:
        raise ValueError("no eligible planted positive")
    a, s = set(rules), set(scored)
    a_pos, s_pos = np.array([k in a for k in pos]), np.array([k in s for k in pos])
    a_neg = np.array([k in a for k in neg], dtype=bool)
    s_neg = np.array([k in s for k in neg], dtype=bool)
    ip, ineg = stratified_draws(np.random.default_rng(seed), len(pos), len(neg), resamples)
    hits_a, hits_s = a_pos[ip].sum(axis=1), s_pos[ip].sum(axis=1)
    recall = _interval((hits_s - hits_a) / len(pos))
    sel_a = hits_a + a_neg[ineg].sum(axis=1)
    sel_s = hits_s + s_neg[ineg].sum(axis=1)
    usable = (sel_a > 0) & (sel_s > 0)
    precision = None
    if usable.any():
        diff = hits_s[usable] / sel_s[usable] - hits_a[usable] / sel_a[usable]
        precision = _interval(diff)
    return Bootstrap(recall, precision, int((~usable).sum()))


def compare(
    pool: Sequence[UUID],
    rows: Mapping[UUID, dup.Row],
    scores: Mapping[UUID, float],
    labels: Mapping[UUID, Plant],
    k: int = K,
) -> Comparison | Unavailable:
    """Compare both approaches on one eligible population.

    Args:
        pool (Sequence[UUID]): The eligible population.
        rows (Mapping[UUID, dup.Row]): Rows by id.
        scores (Mapping[UUID, float]): Model scores for the pool.
        labels (Mapping[UUID, Plant]): Planted labels.
        k (int): Capacity.

    Returns:
        Comparison | Unavailable: The result, or why there is none.
    """
    if len(pool) < k:
        return Unavailable(f"fewer than K eligible payments ({len(pool)} < {k})")
    known = _labelled(labels, pool)
    positives = sum(1 for v in known.values() if v is Label.POSITIVE)
    negatives = len(known) - positives
    if not positives:
        return Unavailable("no eligible planted positive")
    if not negatives:
        return Unavailable("missing labels")
    by_amount, by_score = amount_queue(pool, rows, k), score_queue(pool, scores, rows, k)
    rules, scored = measure(by_amount, pool, labels), measure(by_score, pool, labels)
    assert rules.recall is not None and scored.recall is not None  # noqa: S101 - positives > 0
    a, b = rules.precision, scored.precision
    return Comparison(
        rules=rules,
        model=scored,
        d_recall=scored.recall - rules.recall,
        d_precision=None if a is None or b is None else b - a,
        bootstrap=bootstrap(by_amount, by_score, pool, labels),
        eligible=len(pool),
        positives=positives,
        negatives=negatives,
    )


def adopt(c: Comparison) -> bool:
    """Apply the adoption criteria to an available comparison.

    Args:
        c (Comparison): The comparison.

    Returns:
        bool: True only if recall gains ≥ 0.10, its interval's lower bound is above 0 and
        the model's K holds no more than two planted hard negatives beyond the rules'.
    """
    return (
        c.d_recall >= RECALL_GAIN
        and c.bootstrap.recall.low > 0
        and c.model.negatives_in_k <= c.rules.negatives_in_k + HARD_NEGATIVE_MARGIN
    )


class Decision(StrEnum):
    """The outcome of an evaluation."""

    ADOPT = "ADOPT"
    RETAIN = "RETAIN"
    """An available comparison in which a criterion failed: a measured negative result."""
    UNAVAILABLE = "UNAVAILABLE"
    """No comparison: neither adoption nor a negative result."""


def decision(result: Comparison | Unavailable) -> Decision:
    """Name the outcome.

    Args:
        result (Comparison | Unavailable): The comparison.

    Returns:
        Decision: ADOPT, RETAIN or UNAVAILABLE.
    """
    if isinstance(result, Unavailable):
        return Decision.UNAVAILABLE
    return Decision.ADOPT if adopt(result) else Decision.RETAIN


# --- The evaluation ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _SplitRun:
    rows: dict[UUID, dup.Row]
    pool: list[UUID]
    features: dict[UUID, feat.Features]
    background: dict[UUID, feat.Features]
    labels: dict[UUID, Plant]
    flags: set[UUID]
    counts: dict[str, int]


def _prepare(
    policy: dup.SourcePolicy, data: data_dir.Data, record: frozen.Frozen, split: Split
) -> _SplitRun:
    own = record.allocation[split.name]
    # History is per supplier, so the split's own third is all its features and flags read.
    real = [p for p in data.rows if p.row.supplier in own]
    real_targets = planted.targets(real, split, record.allocation)
    # The background first, without plants: its eligibility, history and rule flags, and
    # the training window, never depend on a planted row.
    found = feat.features(policy, real, data.slots, split.month)
    run = anom.evaluate(policy, split.month, [p.row for p in real], data.slots, {})
    flags = {f.payment.id for f in run.flags}
    background = eligible(real_targets, found, flags, set())
    # Plants are then scored over the real rows and their own split's plants, so a burst
    # keeps its companions' history; only labelled plants join the population.
    plants = record.plants[split.name]
    labels = {p.row.id: record.labels[p.row.id] for p in plants}
    companions = {k for k, p in labels.items() if p.label is Label.COMPANION}
    with_plants = real + plants
    planted_found = feat.features(policy, with_plants, data.slots, split.month)
    planted_run = anom.evaluate(policy, split.month, [p.row for p in with_plants], data.slots, {})
    planted_flags = {f.payment.id for f in planted_run.flags} & set(labels)
    measured = eligible(
        planted.targets(plants, split, record.allocation), planted_found, planted_flags, companions
    )
    rows = {p.row.id: p.row for p in with_plants}
    pool = sorted(background + measured, key=lambda k: rows[k].order)
    scoreable = {k: f for k in background if isinstance(f := found[k], feat.Features)}
    window = dict(scoreable)
    scoreable |= {k: f for k in measured if isinstance(f := planted_found[k], feat.Features)}
    known = _labelled(labels, measured)
    counts = {
        "source_rows": data.source_rows.get(split.month, 0),
        "resolved_rows": sum(1 for p in real if p.row.period == split.month),
        "date_covered_rows": sum(
            1 for k in real_targets if found[k] is not feat.Unscored.HISTORY_GAP
        ),
        "scoreable_rows": sum(1 for k in real_targets if isinstance(found[k], feat.Features)),
        "eligible_rows": len(background),
        "rule_flagged_rows": sum(1 for k in real_targets if k in flags),
        "planted_positives": sum(1 for p in labels.values() if p.label is Label.POSITIVE),
        "planted_negatives": sum(1 for p in labels.values() if p.label is Label.NEGATIVE),
        "eligible_planted_positives": sum(1 for v in known.values() if v is Label.POSITIVE),
        "eligible_planted_negatives": sum(1 for v in known.values() if v is Label.NEGATIVE),
        "eligible_population": len(pool),
    }
    return _SplitRun(rows, pool, scoreable, window, labels, flags | planted_flags, counts)


def _overlap(data: data_dir.Data, record: frozen.Frozen) -> bool:
    thirds = list(record.allocation.values())
    if any(a & b for i, a in enumerate(thirds) for b in thirds[i + 1 :]):
        return True
    real = {p.row.id for p in data.rows}
    for split in record.spec.splits:
        own = record.allocation[split.name]
        for p in record.plants[split.name]:
            if p.row.id in real or p.row.supplier not in own or p.row.period != split.month:
                return True
    return False


def _num(x: Fraction | None) -> float | None:
    return None if x is None else float(x)


def _measures(m: Measures) -> dict[str, Any]:
    return {
        "recall": _num(m.recall),
        "precision": _num(m.precision),
        "unlabelled_in_k": m.unlabelled,
        "positives_in_k": m.positives_in_k,
        "negatives_in_k": m.negatives_in_k,
        "labelled_in_k": m.labelled_in_k,
    }


def _families(f: dict[str, Fraction | None]) -> dict[str, float | None]:
    return {k: _num(v) for k, v in f.items()}


def _track(path: Path, report: dict[str, Any]) -> None:
    """Log the run to a local MLflow store: a record, never a gate."""
    import mlflow  # imported only when a run is logged: it is slow to load

    path.mkdir(parents=True, exist_ok=True)
    # A local SQLite file in the git-ignored folder: MLflow's plain file store is retired.
    mlflow.set_tracking_uri(f"sqlite:///{(path / 'mlflow.db').resolve().as_posix()}")
    name = "anomaly-comparison"
    if mlflow.get_experiment_by_name(name) is None:
        mlflow.create_experiment(name, artifact_location=(path / "artifacts").resolve().as_uri())
    mlflow.set_experiment(name)
    with mlflow.start_run():
        mlflow.log_params({f"version_{k}": v for k, v in report["versions"].items()})
        mlflow.log_param("decision", report["decision"])
        test = report.get("test", {})
        for side in ("rules", "rules_plus_model"):
            for key, value in test.get(side, {}).items():
                if isinstance(value, int | float):
                    mlflow.log_metric(f"test_{side}_{key}", float(value))
        mlflow.log_dict(report, "report.json")


def eligibility(
    data: data_dir.Data, record: frozen.Frozen, frozen_sha: str
) -> tuple[dict[str, Any], dict[str, _SplitRun]]:
    """Count each split's rows and check every stop threshold, before any fit.

    Args:
        data (data_dir.Data): The data the record was frozen from.
        record (frozen.Frozen): The checked frozen record.
        frozen_sha (str): Its hash.

    Returns:
        tuple: The report (``eligible`` true, or false with its ``reason``) and the splits.

    Raises:
        feat.MixedTenantsError: The data holds more than one tenant.
    """
    spec = record.spec
    report: dict[str, Any] = {
        "versions": {
            "features": feat.FEATURE_VERSION,
            "rules": anom.fingerprint(),
            "frozen": frozen_sha,
            "data": record.data,
            "spec": spec.version,
            "sklearn": sklearn.__version__,
        },
        "k": K,
        "criteria": {
            "recall_gain": float(RECALL_GAIN),
            "recall_lower_bound_above": 0.0,
            "hard_negative_margin": HARD_NEGATIVE_MARGIN,
            "resamples": RESAMPLES,
            "bootstrap_seed": BOOTSTRAP_SEED,
        },
        "post_dissolution": "not evaluated: the data carries no company evidence",
        "eligible": False,
    }
    if len({p.tenant for p in data.rows}) > 1:
        raise feat.MixedTenantsError
    if _overlap(data, record):
        report["reason"] = "overlap"
        return report, {}
    policy = dup.POLICIES[spec.source]
    runs = {s.name: _prepare(policy, data, record, s) for s in spec.splits}
    report["splits"] = {
        s.name: {
            "month": s.month.isoformat()[:7],
            "counts": runs[s.name].counts,
            "common_rule_coverage": _num(common_coverage(runs[s.name].labels, runs[s.name].flags)),
        }
        for s in spec.splits
    }
    floors = {"development": MIN_DEVELOPMENT, "validation": K, "test": K}
    for name, floor in floors.items():
        # Real rows only: the planted rows never lift a split over its floor.
        real = runs[name].counts["eligible_rows"]
        if real < floor:
            report["reason"] = f"{name} has {real} eligible rows (< {floor})"
            return report, runs
    report["eligible"] = True
    return report, runs


def _check(fitted: model.Model, run: _SplitRun, key: str) -> dict[str, float | None]:
    queue = score_queue(run.pool, fitted.score(run.features), run.rows)
    recall = measure(queue, run.pool, run.labels).recall
    return {key: _num(recall), "random_recall": _num(random_recall(len(run.pool)))}


def evaluate(data: data_dir.Data, record: frozen.Frozen, frozen_sha: str) -> dict[str, Any]:
    """Run the frozen comparison: eligibility, one fit, sanity checks, one test score.

    Args:
        data (data_dir.Data): The data the record was frozen from.
        record (frozen.Frozen): The checked frozen record.
        frozen_sha (str): Its hash.

    Returns:
        dict: The report.
    """
    report, runs = eligibility(data, record, frozen_sha)

    def unavailable(reason: str) -> dict[str, Any]:
        report["decision"], report["reason"] = Decision.UNAVAILABLE.value, reason
        return report

    if not report["eligible"]:
        return unavailable(report["reason"])
    params = record.spec.params
    report["model"] = asdict(params)
    dev, val, test = runs["development"], runs["validation"], runs["test"]
    fitted = model.fit(dev.background, params)
    # Sanity checks, never a selection: the parameters are fixed by the spec.
    report["validation"] = _check(fitted, val, "recall")
    report["development"] = _check(fitted, dev, "recall_check")

    scores = fitted.score(test.features)
    again = model.fit(dev.background, params)
    report["repeat_run_match"] = again.hash == fitted.hash and again.score(test.features) == scores
    report["versions"]["model"] = fitted.hash
    by_amount = amount_queue(test.pool, test.rows)
    by_score = score_queue(test.pool, scores, test.rows)
    report["test"] = {
        "random_recall": _num(random_recall(len(test.pool))),
        "family_recall": {
            "rules": _families(family_recall(by_amount, test.pool, test.labels)),
            "rules_plus_model": _families(family_recall(by_score, test.pool, test.labels)),
        },
    }
    result = compare(test.pool, test.rows, scores, test.labels)
    if isinstance(result, Unavailable):
        return unavailable(result.reason)
    report["test"] |= {
        "rules": _measures(result.rules),
        "rules_plus_model": _measures(result.model),
        "difference": {"recall": float(result.d_recall), "precision": _num(result.d_precision)},
        "bootstrap": asdict(result.bootstrap),
    }
    report["decision"] = decision(result).value
    return report


def _write(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``freeze``, ``eligibility`` or ``evaluate``.

    Args:
        argv (Sequence[str] | None): Arguments.

    Returns:
        int: Exit status.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.ml")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("freeze", help="write the frozen record before any fit")
    f.add_argument("--data", type=Path, required=True)
    f.add_argument("--spec", type=Path, required=True)
    f.add_argument("--out", type=Path, required=True)
    for name, text in (
        ("eligibility", "count each split and check the stop thresholds; no fit"),
        ("evaluate", "run the frozen comparison"),
    ):
        e = sub.add_parser(name, help=text)
        e.add_argument("--data", type=Path, required=True)
        e.add_argument("--frozen", type=Path, required=True)
        e.add_argument("--expect", required=True, help="the SHA-256 recorded before the fit")
        e.add_argument("--report", type=Path, required=True)
        if name == "evaluate":
            e.add_argument("--tracking", type=Path, default=Path("captures/mlruns"))
    args = parser.parse_args(argv)
    data = data_dir.read_data(args.data)
    if args.command == "freeze":
        print(frozen.freeze(args.spec, data, args.out))
        return 0
    record = frozen.read_frozen(args.frozen, args.expect, data)
    if args.command == "eligibility":
        _write(args.report, eligibility(data, record, args.expect)[0])
        return 0
    report = evaluate(data, record, args.expect)
    try:
        _track(args.tracking, report)
        report["tracking"] = "written"
    except Exception as exc:  # tracking is logging only; the report stands
        report["tracking"] = f"not written: {type(exc).__name__}"
    _write(args.report, report)
    return 0
