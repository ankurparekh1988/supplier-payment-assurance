"""The synthetic source: deterministic Leeds-layout months with a known set of duplicates."""

import asyncio
import csv
import hashlib
import io
from collections import Counter
from datetime import date

import pytest

from spa.adapters.councils.leeds import HEADER
from spa.adapters.councils.synthetic import SPEC, SyntheticSource, month_rows

SEPTEMBER, OCTOBER = date(2026, 9, 1), date(2026, 10, 1)


def _rows(body: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body.decode("cp1252"), newline="")))


def test_the_spec_is_the_leeds_layout_labelled_synthetic() -> None:
    assert (SPEC.source, SPEC.adapter_version, SPEC.header) == (
        "leeds-spending",
        "leeds-synthetic/1",
        HEADER,
    )
    assert SPEC.licence.licence == "synthetic"
    assert "synthetic" in SPEC.licence.publisher_statement.lower()


def test_a_month_is_deterministic_and_downloads_as_its_own_file() -> None:
    source = SyntheticSource(records=400, pairs=5, boundary=3)
    first = asyncio.run(source.fetch(SEPTEMBER, None))
    again = asyncio.run(source.fetch(SEPTEMBER, None))
    other = asyncio.run(source.fetch(OCTOBER, None))
    assert first.body == again.body != other.body
    assert first.sha256 == hashlib.sha256(first.body).hexdigest()
    assert first.url == first.effective_url == "synthetic://leeds-layout/2026-09"
    rows = _rows(first.body)
    assert tuple(rows[0]) == HEADER and len(rows) == 401


def test_only_the_planted_rows_share_a_supplier_and_amount() -> None:
    rows = month_rows(SEPTEMBER, records=400, pairs=5, boundary=3)
    assert len(rows) == 400
    beneficiary, amount, ref = (
        HEADER.index(n) for n in ("Beneficiary Name", "Amount", "Transaction Number")
    )
    shared = Counter((r[beneficiary], r[amount]) for r in rows)
    repeated = {key for key, n in shared.items() if n > 1}
    assert len(repeated) == 5 and all(n == 2 for key, n in shared.items() if key in repeated)
    assert all(float(a) >= 500 for (_, a) in repeated)  # rule 3's floor
    assert len({r[ref] for r in rows}) == 400


def test_boundary_rows_pair_across_consecutive_months() -> None:
    beneficiary, amount, day = (
        HEADER.index(n) for n in ("Beneficiary Name", "Amount", "Payment Date")
    )
    sept = month_rows(SEPTEMBER, records=400, pairs=5, boundary=3)
    octo = month_rows(OCTOBER, records=400, pairs=5, boundary=3)
    late = {(r[beneficiary], r[amount]): r[day] for r in sept if r[day].startswith("28/")}
    early = {(r[beneficiary], r[amount]): r[day] for r in octo if r[day].startswith("03/")}
    assert len(set(late) & set(early)) == 3  # 28 Sep and 3 Oct: within rule 3's 14 days


@pytest.mark.parametrize(("records", "pairs", "boundary"), [(0, 0, 0), (100_001, 0, 0), (10, 4, 2)])
def test_impossible_sizes_are_refused(records: int, pairs: int, boundary: int) -> None:
    with pytest.raises(ValueError):
        SyntheticSource(records=records, pairs=pairs, boundary=boundary)
