"""Single-payment anomaly rules, ``anom/1`` (SPA-16).

A flag is a triage lead, never a finding. A run evaluates every resolved row of one
target version (tenant, source, period) against four rules:

1. ``UNMATCHED_CREDIT``: a credit with no same-supplier positive of the same amount dated
   in the 31 days up to it, in any publication.
2. ``POST_DISSOLUTION``: a positive payment to a company-form supplier on or after its
   stored dissolution date.
3. ``UNUSUAL_AMOUNT``: at least 5 times the median of the supplier's earlier payments and
   at least £1,000.00 above it.
4. ``OFF_CYCLE``: £500.00 or more, paid within a quarter of the supplier's usual interval
   (21 days or longer) after its last payment.

History is what was published by the target month, so a later publication never
changes an evaluation. Missing evidence is a coded gap with a count, never a flag or a
clear. Pure and deterministic; the rule is frozen by its fingerprint.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.cases import _CTX
from spa.domain.screening import ACTIVE, CEASED, UNKNOWN, CompanyDates, DateStatus, date_status

RULE_VERSION: Final = "anom/1"
HISTORY_DAYS: Final = 92
MIN_HISTORY: Final = 4
RATIO: Final = Decimal(5)
MARGIN: Final = Decimal("1000.00")
MIN_CYCLE: Final = 21
CYCLE_DIVISOR: Final = 4
CYCLE_FLOOR: Final = Decimal("500.00")
CREDIT_DAYS: Final = 31
MEDIUM_FLOOR: Final = dup.MEDIUM_FLOOR

EXPECTED_FINGERPRINT: Final[str | None] = (
    "3afe4828df5acec479027862477f5c34aab20c7ecd42ad4d7c90dd90bf440804"
)
"""The frozen ``anom/1`` (D4). Nothing publishes unless the running rule matches; any change
is a new rule version and a new approval."""


class Kind(StrEnum):
    """The rules, in output order."""

    UNMATCHED_CREDIT = "UNMATCHED_CREDIT"
    POST_DISSOLUTION = "POST_DISSOLUTION"
    UNUSUAL_AMOUNT = "UNUSUAL_AMOUNT"
    OFF_CYCLE = "OFF_CYCLE"


class Gap(StrEnum):
    """Why a rule could not be evaluated."""

    UNALIGNED = "UNALIGNED"
    HISTORY_GAP = "HISTORY_GAP"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    COMPANY_NOT_LINKED = "COMPANY_NOT_LINKED"
    COMPANY_EVIDENCE_UNRELIABLE = "COMPANY_EVIDENCE_UNRELIABLE"
    COMPANY_STATUS_UNKNOWN = "COMPANY_STATUS_UNKNOWN"
    COMPANY_DATES_UNKNOWN = "COMPANY_DATES_UNKNOWN"
    STATUS_AFTER_CHECK = "STATUS_AFTER_CHECK"


class Verdict(StrEnum):
    """A rule's result for one row."""

    FLAGGED = "FLAGGED"
    CLEAR = "CLEAR"
    GAP = "GAP"
    NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True, slots=True)
class CompanyFact:
    """The stored company profile a supplier's current link rests on.

    Attributes:
        number (str): The company number.
        incorporated_on (date | None): Date of creation.
        dissolved_on (date | None): Date of cessation.
        status (str): Raw status, as stored.
        checked_at (datetime): When that profile was read.
        method (str): How the link was made.
        link_version (int): The link's version.
        check_id (UUID): The stored profile check.
    """

    number: str
    incorporated_on: date | None
    dissolved_on: date | None
    status: str
    checked_at: datetime
    method: str
    link_version: int
    check_id: UUID


CompanyEvidence = CompanyFact | Literal[Gap.COMPANY_NOT_LINKED, Gap.COMPANY_EVIDENCE_UNRELIABLE]
"""Only company-form suppliers appear; an absent supplier is not applicable."""


@dataclass(frozen=True, slots=True)
class RuleOutcome:
    """One rule's result for one row.

    Attributes:
        kind (Kind): The rule.
        verdict (Verdict): Its result.
        gap (Gap | None): The reason, for a gap.
        evidence (tuple): Sorted (name, value) pairs.
    """

    kind: Kind
    verdict: Verdict
    gap: Gap | None
    evidence: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Flag:
    """A flagged payment.

    Attributes:
        payment (dup.Row): The row.
        kind (Kind): The rule.
        severity (dup.Severity): Review order only.
    """

    payment: dup.Row
    kind: Kind
    severity: dup.Severity


@dataclass(frozen=True, slots=True)
class Evaluation:
    """A run's results.

    Attributes:
        outcomes (Mapping): Per target row, one outcome per kind in ``Kind`` order.
        flags (tuple): Flags in canonical row order, then kind order.
        counts (Mapping): Rows per (kind, verdict, gap).
    """

    outcomes: Mapping[UUID, tuple[RuleOutcome, ...]]
    flags: tuple[Flag, ...]
    counts: Mapping[tuple[Kind, Verdict, Gap | None], int]


def fingerprint() -> str:
    """Return the fingerprint of the rule as it runs here.

    Returns:
        str: SHA-256, hex, over every parameter and step.
    """
    spec = {
        "rule": RULE_VERSION,
        "kinds": [k.value for k in Kind],
        "history": [HISTORY_DAYS, MIN_HISTORY, "same supplier, positive, earlier, as published"],
        "amount": [str(RATIO), str(MARGIN), "both"],
        "cycle": [MIN_CYCLE, CYCLE_DIVISOR, str(CYCLE_FLOOR), "median interval"],
        "credit": [CREDIT_DAYS, "same supplier, equal positive, any publication"],
        "company": [
            "NOT_LINKED UNRELIABLE STATUS_UNKNOWN DATES_UNKNOWN AFTER_CHECK",
            sorted(CEASED),
            [ACTIVE, UNKNOWN],
        ],
        "coverage": "CURRENT_RESOLVED; history month(d-92-a_fwd)..target; credit slots_for",
        "severity": ["POST_DISSOLUTION HIGH", f"credit, amount MEDIUM >= {MEDIUM_FLOOR}", "LOW"],
        "median": "mean of middle two, exact",
        "order": ["payment_date", "period", "record_number", "payment_id"],
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def require_frozen(expected: str | None = EXPECTED_FINGERPRINT) -> str:
    """Refuse unless the running rule is the approved one.

    Args:
        expected (str | None): The approved fingerprint; None means not frozen yet.

    Returns:
        str: The fingerprint, when it matches.

    Raises:
        RuleNotFrozenError: Not frozen, or the running rule differs.
    """
    actual = fingerprint()
    if expected is None or actual != expected:
        raise dup.RuleNotFrozenError
    return actual


# --- Scope ------------------------------------------------------------------------------


def _month(day: date) -> date:
    return day.replace(day=1)


def _months(first: date, last: date) -> list[date]:
    out, cur = [], _month(first)
    while cur <= _month(last):
        out.append(cur)
        cur = (cur + timedelta(days=32)).replace(day=1)
    return out


def scope(policy: dup.SourcePolicy, period: date) -> list[date]:
    """Return the publication slots a target period's run reads.

    Args:
        policy (dup.SourcePolicy): The source policy.
        period (date): The target month's first day.

    Returns:
        list[date]: From the earliest history slot to the latest credit-match slot.
    """
    back = policy.a_back + HISTORY_DAYS + policy.a_fwd
    forward = policy.a_fwd + policy.a_back
    return _months(period - timedelta(days=back), dup.month_end(period) + timedelta(days=forward))


def history_slots(policy: dup.SourcePolicy, row: dup.Row, target: date) -> list[date]:
    """Return the slots a row's history needs.

    Args:
        policy (dup.SourcePolicy): The source policy.
        row (dup.Row): The target row.
        target (date): The target month.

    Returns:
        list[date]: From the month that can hold its earliest history row to the target.
    """
    return _months(row.date - timedelta(days=HISTORY_DAYS + policy.a_fwd), target)


def credit_slots(policy: dup.SourcePolicy, row: dup.Row) -> list[date]:
    """Return the slots that could hold a credit's match.

    Args:
        policy (dup.SourcePolicy): The source policy.
        row (dup.Row): The credit.

    Returns:
        list[date]: Every slot an aligned positive dated in its window can sit in.
    """
    return dup.slots_for(policy, row.date - timedelta(days=CREDIT_DAYS), row.date)


# --- Evaluation ---------------------------------------------------------------------------


def _median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return _CTX.divide(_CTX.add(ordered[mid - 1], ordered[mid]), 2)


def _severity(amount: Decimal) -> dup.Severity:
    return dup.Severity.MEDIUM if abs(amount) >= MEDIUM_FLOOR else dup.Severity.LOW


def _outcome(
    kind: Kind, verdict: Verdict, gap: Gap | None = None, /, **evidence: object
) -> RuleOutcome:
    pairs = tuple(sorted((k, str(v)) for k, v in evidence.items()))
    return RuleOutcome(kind, verdict, gap, pairs)


class SupplierRows:
    """One supplier's rows in canonical order, searchable by date."""

    def __init__(self, rows: list[dup.Row]) -> None:
        """Index rows already in canonical order.

        Args:
            rows (list[dup.Row]): One supplier's rows, sorted by ``order``.
        """
        self.rows = rows
        self.keys = [r.order for r in rows]

    def between(self, low: date, high: date) -> list[dup.Row]:
        """Return the rows dated from ``low`` to ``high``, inclusive.

        Args:
            low (date): First day.
            high (date): Last day.

        Returns:
            list[dup.Row]: In canonical order.
        """
        lo = bisect.bisect_left(self.keys, (low,))
        hi = bisect.bisect_left(self.keys, (high + timedelta(days=1),))
        return self.rows[lo:hi]

    def before(self, row: dup.Row, low: date) -> list[dup.Row]:
        """Return the rows dated from ``low`` that come before ``row``.

        Args:
            row (dup.Row): The row.
            low (date): First day.

        Returns:
            list[dup.Row]: In canonical order.
        """
        lo = bisect.bisect_left(self.keys, (low,))
        return self.rows[lo : bisect.bisect_left(self.keys, row.order)]


def history(
    policy: dup.SourcePolicy,
    states: Mapping[date, dup.SlotState],
    supplier: SupplierRows,
    row: dup.Row,
    target: date,
) -> list[dup.Row] | tuple[Gap, dict[str, object]]:
    """Return a row's history as published by ``target``, or why it has none.

    The one definition both history rules and the ``feat/1`` features read.

    Args:
        policy (dup.SourcePolicy): The source policy.
        states (Mapping[date, dup.SlotState]): Slot states by month.
        supplier (SupplierRows): The row's supplier's rows.
        row (dup.Row): The row.
        target (date): The month the history is as published by.

    Returns:
        list | tuple: Earlier positives in the 92 days before it, or a gap and its evidence.
    """
    if not dup.aligned(policy, row):
        return Gap.UNALIGNED, {}
    months = history_slots(policy, row, target)
    missing = [m for m in months if states.get(m) is not dup.SlotState.CURRENT_RESOLVED]
    if missing:
        return Gap.HISTORY_GAP, {"missing": _months_text(missing)}
    earlier = supplier.before(row, row.date - timedelta(days=HISTORY_DAYS))
    found = [r for r in earlier if r.amount > 0 and r.period <= target]
    if len(found) < MIN_HISTORY:
        return Gap.INSUFFICIENT_HISTORY, {"history": len(found)}
    return found


class _Run:
    def __init__(
        self,
        policy: dup.SourcePolicy,
        target: date,
        rows: Sequence[dup.Row],
        slots: Sequence[dup.Slot],
        companies: Mapping[UUID, CompanyEvidence],
    ) -> None:
        self.policy, self.target, self.companies = policy, target, companies
        self.states = {s.period: s.state for s in slots}
        grouped: dict[UUID, list[dup.Row]] = defaultdict(list)
        for r in sorted(rows, key=lambda r: r.order):
            grouped[r.supplier].append(r)
        self.suppliers = {k: SupplierRows(v) for k, v in grouped.items()}

    def _missing(self, months: list[date]) -> list[date]:
        return [m for m in months if self.states.get(m) is not dup.SlotState.CURRENT_RESOLVED]

    def credit(self, row: dup.Row) -> RuleOutcome:
        kind = Kind.UNMATCHED_CREDIT
        if row.amount >= 0:
            return _outcome(kind, Verdict.NOT_APPLICABLE)
        if not dup.aligned(self.policy, row):
            return _outcome(kind, Verdict.GAP, Gap.UNALIGNED)
        missing = self._missing(credit_slots(self.policy, row))
        if missing:
            return _outcome(kind, Verdict.GAP, Gap.HISTORY_GAP, missing=_months_text(missing))
        window = self.suppliers[row.supplier].between(
            row.date - timedelta(days=CREDIT_DAYS), row.date
        )
        found = sum(1 for r in window if r.amount == -row.amount)
        return _outcome(kind, Verdict.CLEAR if found else Verdict.FLAGGED, candidates=found)

    def history(self, row: dup.Row) -> list[dup.Row] | RuleOutcome:
        """Return the row's history, or the gap that stops both history rules."""
        found = history(self.policy, self.states, self.suppliers[row.supplier], row, self.target)
        if isinstance(found, tuple):
            gap, evidence = found
            return _outcome(Kind.UNUSUAL_AMOUNT, Verdict.GAP, gap, **evidence)
        return found

    def amount(self, row: dup.Row, found: list[dup.Row]) -> RuleOutcome:
        median = _median([r.amount for r in found])
        flagged = row.amount >= _CTX.multiply(RATIO, median) and (
            _CTX.subtract(row.amount, median) >= MARGIN
        )
        return _outcome(
            Kind.UNUSUAL_AMOUNT,
            Verdict.FLAGGED if flagged else Verdict.CLEAR,
            as_of=self.target.isoformat()[:7],
            history=len(found),
            median=median,
            # Once for both history rules: the detail shows these payments' dates and amounts.
            payments=",".join(str(r.id) for r in found),
        )

    def cycle(self, row: dup.Row, found: list[dup.Row]) -> RuleOutcome:
        intervals = [Decimal((b.date - a.date).days) for a, b in itertools.pairwise(found)]
        cycle = _median(intervals)
        since = (row.date - found[-1].date).days
        flagged = cycle >= MIN_CYCLE and Decimal(since) <= _CTX.divide(cycle, CYCLE_DIVISOR)
        return _outcome(
            Kind.OFF_CYCLE,
            Verdict.FLAGGED if flagged else Verdict.CLEAR,
            as_of=self.target.isoformat()[:7],
            cycle_days=cycle,
            days_since=since,
            history=len(found),
        )

    def company(self, row: dup.Row) -> RuleOutcome:
        kind = Kind.POST_DISSOLUTION
        evidence = self.companies.get(row.supplier)
        if row.amount <= 0 or evidence is None:
            return _outcome(kind, Verdict.NOT_APPLICABLE)
        if not isinstance(evidence, CompanyFact):
            return _outcome(kind, Verdict.GAP, evidence)
        status = evidence.status.strip()
        facts: dict[str, object] = {
            "company": evidence.number,
            "status": status,
            "incorporated_on": evidence.incorporated_on,
            "dissolved_on": evidence.dissolved_on,
            "checked_at": evidence.checked_at.astimezone(UTC).isoformat(),
            "method": evidence.method,
            "check": evidence.check_id,
        }
        if status in ("", UNKNOWN) or (status == ACTIVE and evidence.dissolved_on is not None):
            return _outcome(kind, Verdict.GAP, Gap.COMPANY_STATUS_UNKNOWN, **facts)
        dates = CompanyDates(evidence.incorporated_on, evidence.dissolved_on, status)
        existed = date_status(row.date, dates)
        if existed is DateStatus.UNKNOWN:
            return _outcome(kind, Verdict.GAP, Gap.COMPANY_DATES_UNKNOWN, **facts)
        checked = evidence.checked_at.astimezone(UTC).date()
        if evidence.dissolved_on is None and row.date > checked:
            return _outcome(kind, Verdict.GAP, Gap.STATUS_AFTER_CHECK, **facts)
        verdict = Verdict.FLAGGED if existed is DateStatus.AFTER_DISSOLUTION else Verdict.CLEAR
        return _outcome(kind, verdict, **facts)

    def row(self, row: dup.Row) -> tuple[RuleOutcome, ...]:
        credit, company = self.credit(row), self.company(row)
        if row.amount <= 0:
            na = Verdict.NOT_APPLICABLE
            return (
                credit,
                company,
                _outcome(Kind.UNUSUAL_AMOUNT, na),
                _outcome(Kind.OFF_CYCLE, na),
            )
        found = self.history(row)
        if isinstance(found, RuleOutcome):
            amount = found
            cycle = RuleOutcome(Kind.OFF_CYCLE, found.verdict, found.gap, found.evidence)
        else:
            amount, cycle = self.amount(row, found), self.cycle(row, found)
        if row.amount < CYCLE_FLOOR:
            cycle = _outcome(Kind.OFF_CYCLE, Verdict.NOT_APPLICABLE)
        return (credit, company, amount, cycle)


def _months_text(months: list[date]) -> str:
    return ",".join(m.isoformat()[:7] for m in months)


def _flag_severity(kind: Kind, amount: Decimal) -> dup.Severity:
    if kind is Kind.POST_DISSOLUTION:
        return dup.Severity.HIGH
    if kind is Kind.OFF_CYCLE:
        return dup.Severity.LOW
    return _severity(amount)


def evaluate(
    policy: dup.SourcePolicy,
    target: date,
    rows: Sequence[dup.Row],
    slots: Sequence[dup.Slot],
    companies: Mapping[UUID, CompanyEvidence],
) -> Evaluation:
    """Evaluate every row of the target month under ``anom/1``.

    Args:
        policy (dup.SourcePolicy): The source policy.
        target (date): The target month's first day.
        rows (Sequence[dup.Row]): Every resolved row of the read slots.
        slots (Sequence[dup.Slot]): The read slots and their states.
        companies (Mapping[UUID, CompanyEvidence]): Company-form suppliers' evidence.

    Returns:
        Evaluation: Outcomes per target row, flags and counts.
    """
    run = _Run(policy, target, rows, slots, companies)
    outcomes: dict[UUID, tuple[RuleOutcome, ...]] = {}
    flags: list[Flag] = []
    counts: Counter[tuple[Kind, Verdict, Gap | None]] = Counter()
    for row in sorted((r for r in rows if r.period == target), key=lambda r: r.order):
        result = run.row(row)
        outcomes[row.id] = result
        for o in result:
            counts[(o.kind, o.verdict, o.gap)] += 1
            if o.verdict is Verdict.FLAGGED:
                flags.append(Flag(row, o.kind, _flag_severity(o.kind, row.amount)))
    return Evaluation(outcomes, tuple(flags), dict(counts))
