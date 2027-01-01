"""Builders for ``anom/1`` tests: Leeds rows, slots and company evidence."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid5

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup

LEEDS = dup.POLICIES["leeds-spending"]
SEP = date(2026, 9, 1)
S = UUID("00000000-0000-0000-0000-00000000000a")
T = UUID("00000000-0000-0000-0000-00000000000b")
_NS = UUID("6f0c4c83-61e4-4c35-9f43-7b0d3a3b6f10")
_counter = iter(range(1, 1_000_000))


def month(day: date) -> date:
    return day.replace(day=1)


def row(
    day: date,
    amount: str | Decimal,
    *,
    period: date | None = None,
    supplier: UUID = S,
    record: int | None = None,
) -> dup.Row:
    n = next(_counter) if record is None else record
    published = period or month(day)
    return dup.Row(
        id=uuid5(_NS, f"{published}-{n}-{day}-{amount}-{supplier}"),
        manifest_id=uuid5(_NS, f"manifest-{published}"),
        period=published,
        record=n,
        date=day,
        amount=Decimal(amount),
        reference=None,
        expense=None,
        supplier=supplier,
    )


def months(first: date, last: date) -> list[date]:
    out, m = [], month(first)
    while m <= month(last):
        out.append(m)
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def slots(
    states: Mapping[date, dup.SlotState] | None = None,
    first: date = date(2026, 3, 1),
    last: date = date(2026, 12, 1),
) -> list[dup.Slot]:
    """Every month current unless ``states`` says otherwise."""
    given = dict(states or {})
    return [dup.Slot(m, given.get(m, dup.SlotState.CURRENT_RESOLVED)) for m in months(first, last)]


def fact(
    incorporated: date | None = date(2010, 1, 1),
    dissolved: date | None = None,
    status: str = "active",
    checked: datetime = datetime(2026, 12, 31, 4, 0, tzinfo=UTC),
) -> anom.CompanyFact:
    return anom.CompanyFact(
        number="01234567",
        incorporated_on=incorporated,
        dissolved_on=dissolved,
        status=status,
        checked_at=checked,
        method="AUTO_EXACT_CURRENT",
        link_version=1,
        check_id=UUID("00000000-0000-0000-0000-0000000000c1"),
    )


def evaluate(
    rows: Iterable[dup.Row],
    *,
    states: Mapping[date, dup.SlotState] | None = None,
    companies: Mapping[UUID, anom.CompanyEvidence] | None = None,
    target: date = SEP,
) -> anom.Evaluation:
    return anom.evaluate(LEEDS, target, list(rows), slots(states), companies or {})


def outcome(evaluation: anom.Evaluation, payment: dup.Row, kind: anom.Kind) -> anom.RuleOutcome:
    [found] = [o for o in evaluation.outcomes[payment.id] if o.kind is kind]
    return found


def history(amount: str, *days: date, supplier: UUID = S) -> list[dup.Row]:
    return [row(d, amount, supplier=supplier) for d in days]
