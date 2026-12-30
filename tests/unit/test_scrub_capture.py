"""The capture scrub: nothing identifying survives, and the result still replays."""

import json
from pathlib import Path

from scripts.screening.scrub_capture import scrub

from spa.adapters.companies_house import CompaniesHouse, Limits, RequestBudget
from tests.unit.test_companies_house_replay import FIXTURES, SUPPLIER, Replay

REAL = FIXTURES / "synthetic"  # stands in for a raw capture


def _all_text(directory: Path) -> str:
    return "\n".join(p.read_text("utf-8") for p in sorted(directory.iterdir()))


def test_no_name_number_or_address_survives(tmp_path: Path) -> None:
    assert scrub(REAL, tmp_path) == 6
    text = _all_text(tmp_path)
    for leaked in ("ACME", "Acme", "GENERIC", "01234567", "04444444", "LS1 4AP", "LS2 9JT",
                   "Example Street", "Leeds", "links", "address_snippet"):  # fmt: skip
        assert leaked not in text, leaked
    profile = json.loads((tmp_path / "0002.json").read_text("utf-8"))
    assert profile["company_name"] == "SYNTHETIC COMPANY 1 LIMITED"
    assert profile["previous_company_names"][0]["name"].startswith("SYNTHETIC COMPANY ")
    assert (profile["company_status"], profile["date_of_creation"]) == ("active", "2010-01-04")


async def test_the_scrubbed_capture_replays_with_the_same_shape(tmp_path: Path) -> None:
    scrub(REAL, tmp_path)
    replay = Replay(tmp_path)
    ch = CompaniesHouse("k", RequestBudget(Limits()), Limits(), "https://ch.test", replay)
    [first] = [r for r in json.loads((tmp_path / "index.json").read_text("utf-8"))[:1]]
    query = first["request"].split("q=", 1)[1].split("&", 1)[0].replace("+", " ")
    found = await ch.search(query, SUPPLIER)
    assert [c.status for c in found.listed] == ["active", "active", "dissolved"]
    number = found.listed[0].number
    assert number.startswith("ZZ")
    assert (await ch.profile(number, SUPPLIER)).incorporated_on is not None
