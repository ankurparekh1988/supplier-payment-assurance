"""Planted results for the ``anom/1`` rules: one flag and one clear per rule, one gap per reason.

Every case is a small synthetic set of Leeds-policy rows for September 2026, evaluated by
the real domain code with no database. ``docs/evidence/anomaly-rules.md`` holds the printed
table between its ``planted`` markers, and a unit test keeps the two equal.

Usage:
    uv run python -m scripts.anomaly_planted
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid5

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup

LEEDS = dup.POLICIES["leeds-spending"]
SEP = date(2026, 9, 1)
SUPPLIER = UUID("00000000-0000-0000-0000-00000000000a")
_NS = UUID("6f0c4c83-61e4-4c35-9f43-7b0d3a3b6f10")
_CURRENT = dup.SlotState.CURRENT_RESOLVED

K, V, G = anom.Kind, anom.Verdict, anom.Gap


def _months(first: date, last: date) -> list[date]:
    out, m = [], first
    while m <= last:
        out.append(m)
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def _row(day: date, amount: str, period: date | None = None, n: int = 0) -> dup.Row:
    published = period or day.replace(day=1)
    return dup.Row(
        id=uuid5(_NS, f"{published}-{n}-{day}-{amount}"),
        manifest_id=uuid5(_NS, f"manifest-{published}"),
        period=published,
        record=n,
        date=day,
        amount=Decimal(amount),
        reference=None,
        expense=None,
        supplier=SUPPLIER,
    )


def _company(
    status: str = "active",
    dissolved: date | None = None,
    checked: date = date(2026, 12, 31),
) -> anom.CompanyFact:
    return anom.CompanyFact(
        number="01234567",
        incorporated_on=date(2010, 1, 1),
        dissolved_on=dissolved,
        status=status,
        checked_at=datetime(checked.year, checked.month, checked.day, 4, tzinfo=UTC),
        method="AUTO_EXACT_CURRENT",
        link_version=1,
        check_id=UUID("00000000-0000-0000-0000-0000000000c1"),
    )


def _history(amount: str, *days: date) -> list[dup.Row]:
    return [_row(d, amount, n=i + 1) for i, d in enumerate(days)]


FOUR = (date(2026, 7, 1), date(2026, 7, 20), date(2026, 8, 10), date(2026, 9, 1))
"""Four earlier payments inside the 92 days before 20 September."""
EVERY_28 = (date(2026, 6, 10), date(2026, 7, 8), date(2026, 8, 5), date(2026, 9, 2))
"""Four payments 28 days apart: a cycle of 28 days, a quarter of it 7."""


@dataclass(frozen=True)
class Case:
    """One planted case: the rows, which one to read, and what the rule should say."""

    rule: anom.Kind
    planted: str
    expected: str
    target: Callable[[], dup.Row]
    others: Callable[[], Sequence[dup.Row]] = list
    company: anom.CompanyEvidence | None = None
    missing: tuple[date, ...] = ()
    states: Mapping[date, dup.SlotState] = field(default_factory=dict)


CASES: tuple[Case, ...] = (
    Case(K.UNMATCHED_CREDIT, "-1,200.00 credit, no equal payment in any month", "FLAGGED",
         lambda: _row(date(2026, 9, 20), "-1200.00")),
    Case(K.UNMATCHED_CREDIT, "-1,200.00 credit; 1,200.00 dated 25/08 published in November",
         "CLEAR", lambda: _row(date(2026, 9, 20), "-1200.00"),
         lambda: [_row(date(2026, 8, 25), "1200.00", date(2026, 11, 1))]),
    Case(K.POST_DISSOLUTION, "500.00 paid 20/09; company dissolved 01/09", "FLAGGED",
         lambda: _row(date(2026, 9, 20), "500.00"),
         company=_company("dissolved", date(2026, 9, 1))),
    Case(K.POST_DISSOLUTION, "500.00 paid 20/09; company active, checked 31/12", "CLEAR",
         lambda: _row(date(2026, 9, 20), "500.00"), company=_company()),
    Case(K.UNUSUAL_AMOUNT, "1,100.00 after four of 100.00 (minimum 1,100.00)", "FLAGGED",
         lambda: _row(date(2026, 9, 20), "1100.00"), lambda: _history("100.00", *FOUR)),
    Case(K.UNUSUAL_AMOUNT, "1,099.99 after four of 100.00", "CLEAR",
         lambda: _row(date(2026, 9, 20), "1099.99"), lambda: _history("100.00", *FOUR)),
    Case(K.UNUSUAL_AMOUNT, "1,500.00 after four of 300.00 (minimum 1,500.00)", "FLAGGED",
         lambda: _row(date(2026, 9, 20), "1500.00"), lambda: _history("300.00", *FOUR)),
    Case(K.UNUSUAL_AMOUNT, "1,499.99 after four of 300.00", "CLEAR",
         lambda: _row(date(2026, 9, 20), "1499.99"), lambda: _history("300.00", *FOUR)),
    Case(K.OFF_CYCLE, "500.00 on 09/09, 7 days into a 28-day cycle", "FLAGGED",
         lambda: _row(date(2026, 9, 9), "500.00"), lambda: _history("600.00", *EVERY_28)),
    Case(K.OFF_CYCLE, "500.00 on 10/09, 8 days into a 28-day cycle", "CLEAR",
         lambda: _row(date(2026, 9, 10), "500.00"), lambda: _history("600.00", *EVERY_28)),
    Case(K.UNMATCHED_CREDIT, "-100.00 credit published for September, dated 05/10",
         "GAP UNALIGNED", lambda: _row(date(2026, 10, 5), "-100.00", SEP)),
    Case(K.UNMATCHED_CREDIT, "-1,200.00 credit; November not yet published (later publication)",
         "GAP HISTORY_GAP", lambda: _row(date(2026, 9, 20), "-1200.00"),
         missing=(date(2026, 11, 1),)),
    Case(K.UNUSUAL_AMOUNT, "1,100.00 dated 20/06, published for September (backdated); "
         "March not published", "GAP HISTORY_GAP",
         lambda: _row(date(2026, 6, 20), "1100.00", SEP), missing=(date(2026, 3, 1),)),
    Case(K.UNUSUAL_AMOUNT, "1,100.00 after three earlier payments", "GAP INSUFFICIENT_HISTORY",
         lambda: _row(date(2026, 9, 20), "1100.00"), lambda: _history("100.00", *FOUR[:3])),
    Case(K.POST_DISSOLUTION, "500.00 to a company-form supplier with no company link",
         "GAP COMPANY_NOT_LINKED", lambda: _row(date(2026, 9, 20), "500.00"),
         company=G.COMPANY_NOT_LINKED),
    Case(K.POST_DISSOLUTION, "500.00; the link's profile check did not complete",
         "GAP COMPANY_EVIDENCE_UNRELIABLE", lambda: _row(date(2026, 9, 20), "500.00"),
         company=G.COMPANY_EVIDENCE_UNRELIABLE),
    Case(K.POST_DISSOLUTION, "500.00; company status blank", "GAP COMPANY_STATUS_UNKNOWN",
         lambda: _row(date(2026, 9, 20), "500.00"), company=_company("")),
    Case(K.POST_DISSOLUTION, "500.00; company dissolved with no dissolution date",
         "GAP COMPANY_DATES_UNKNOWN", lambda: _row(date(2026, 9, 20), "500.00"),
         company=_company("dissolved")),
    Case(K.POST_DISSOLUTION, "500.00 paid 20/09; company active when last checked 10/09",
         "GAP STATUS_AFTER_CHECK", lambda: _row(date(2026, 9, 20), "500.00"),
         company=_company(checked=date(2026, 9, 10))),
)  # fmt: skip


def result(case: Case) -> str:
    """Evaluate one planted case; return its rule's verdict, with the gap reason if any.

    Args:
        case (Case): The case.

    Returns:
        str: ``FLAGGED``, ``CLEAR``, ``NOT_APPLICABLE`` or ``GAP <reason>``.
    """
    target = case.target()
    rows = [*case.others(), target]
    slots = [
        dup.Slot(m, case.states.get(m, dup.SlotState.ABSENT if m in case.missing else _CURRENT))
        for m in _months(date(2026, 3, 1), date(2026, 12, 1))
    ]
    companies = {} if case.company is None else {SUPPLIER: case.company}
    evaluation = anom.evaluate(LEEDS, SEP, rows, slots, companies)
    [found] = [o for o in evaluation.outcomes[target.id] if o.kind is case.rule]
    return found.verdict.value + ("" if found.gap is None else f" {found.gap.value}")


def table() -> str:
    """Return the planted results as a Markdown table.

    Returns:
        str: One row per case: rule, what was planted, expected and actual outcome.
    """
    lines = ["| Rule | Planted | Expected | Result |", "| --- | --- | --- | --- |"]
    for case in CASES:
        lines.append(f"| `{case.rule.value}` | {case.planted} | {case.expected} | {result(case)} |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(f"rules {anom.require_frozen()}")
    print(table())
