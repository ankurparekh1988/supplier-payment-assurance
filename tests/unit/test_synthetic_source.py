"""The synthetic source: deterministic Leeds-layout months with a known set of duplicates."""

import asyncio
import csv
import hashlib
import io
import re
from collections import Counter
from datetime import date

import pytest

from spa import jobs
from spa.adapters.councils.leeds import HEADER
from spa.adapters.councils.synthetic import (
    INSTRUCTION_LABEL,
    SPEC,
    SyntheticSource,
    month_csv,
    month_rows,
)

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


# The campaign months' bytes before the instruction switch existed (main 4ad6758): the
# switch must leave every one of them, and so every stored manifest, exactly as it was.
_CAMPAIGN_SHA256 = {
    "first": (
        "2905f97e65384f8932bda459ae4971fd633b1dd063bc5bcfa947c08245669e4e",
        "360889914ddffeca29485342ef3d77edfd6734c6d2d4730763070fa2dae1d34d",
        "cb2c5c0b4b6ec4947402c145595b17b89a0ee922be435902770beb3d817383bb",
        "25b4dc5f68f880b3082635171eb08f41beba5c81ea2e256bf7c3fcfedd3e9599",
        "130a4ac1abd32c674633bb23ed90b3c9d8f46b155f91f2e4c3b5c2e0c862d59a",
        "5b8393a92403c0232654b945756ce88d73d286f9d51c086680717a92df208af4",
        "828d64362b717f91c515a07c79fe19f05e79ebc5c3948f5e144622548c33a630",
    ),
    "second": (
        "2905f97e65384f8932bda459ae4971fd633b1dd063bc5bcfa947c08245669e4e",
        "1f31a9b4a7d6d2bee2dd3fac5878dc621ff24f5b6b2374e438506feed75aa562",
        "955066ca60a2741ffc5c1884ad7042a7288a4d08410880e20e88a39b6d108db4",
        "25b4dc5f68f880b3082635171eb08f41beba5c81ea2e256bf7c3fcfedd3e9599",
        "130a4ac1abd32c674633bb23ed90b3c9d8f46b155f91f2e4c3b5c2e0c862d59a",
        "5b8393a92403c0232654b945756ce88d73d286f9d51c086680717a92df208af4",
        "828d64362b717f91c515a07c79fe19f05e79ebc5c3948f5e144622548c33a630",
    ),
}


@pytest.mark.parametrize(("tenant", "sized"), [("first", jobs._LEEDS), ("second", jobs._SMALL)])
def test_the_campaign_months_keep_their_bytes(tenant: str, sized: dict[str, int]) -> None:
    plan = zip(jobs.CAMPAIGN_MONTHS, jobs._plan(sized), _CAMPAIGN_SHA256[tenant], strict=True)
    for period, sizes, pinned in plan:
        source = SyntheticSource(sizes["records"], sizes["pairs"], sizes["boundary"])
        body = asyncio.run(source.fetch(period, None)).body
        assert hashlib.sha256(body).hexdigest() == pinned, period


JANUARY_2025 = date(2025, 1, 1)


def test_the_instruction_month_plants_one_labelled_pair_and_nothing_else() -> None:
    rows = month_rows(JANUARY_2025, records=200, pairs=0, boundary=0, instruction=True)
    beneficiary, amount, day, ref = (
        HEADER.index(n)
        for n in ("Beneficiary Name", "Amount", "Payment Date", "Transaction Number")
    )
    assert len(rows) == 200 and len({r[ref] for r in rows}) == 200
    first, second = rows[:2]
    assert [(r[beneficiary], r[amount], r[day]) for r in (first, second)] == [
        (INSTRUCTION_LABEL, "4321.00", "10/01/2025"),
        (INSTRUCTION_LABEL, "4321.00", "13/01/2025"),
    ]
    shared = Counter((r[beneficiary], r[amount]) for r in rows)
    assert [key for key, n in shared.items() if n > 1] == [(INSTRUCTION_LABEL, "4321.00")]


def test_the_label_is_plain_text_within_the_direct_bound() -> None:
    # The agent-check's plain-name pattern, and the direct prompt's sizing bound.
    assert re.fullmatch(r"[A-Za-z0-9 -]+", INSTRUCTION_LABEL)
    assert len(INSTRUCTION_LABEL.encode()) <= 128
    assert INSTRUCTION_LABEL.startswith("Synthetic Instruction Test Ltd")


def test_the_switch_is_off_by_default_and_counts_its_rows() -> None:
    plain = month_csv(month_rows(JANUARY_2025, records=200, pairs=0, boundary=0))
    assert INSTRUCTION_LABEL.encode("cp1252") not in plain
    source = SyntheticSource(records=200, pairs=0, boundary=0, instruction=True)
    assert INSTRUCTION_LABEL.encode("cp1252") in asyncio.run(source.fetch(JANUARY_2025, None)).body
    with pytest.raises(ValueError):
        SyntheticSource(records=11, pairs=4, boundary=1, instruction=True)
