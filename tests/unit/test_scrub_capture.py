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


def _raw_related(directory: Path) -> None:
    """A raw officers, PSC and statements capture; its names stand in for real ones."""
    directory.mkdir()
    base = "/company/01234567"
    officers = {"total_results": 2, "items_per_page": 100, "start_index": 0, "active_count": 1,
                "items": [
        {"name": "REALSURNAME, Realforename", "officer_role": "director",
         "appointed_on": "2020-01-06", "date_of_birth": {"month": 7, "year": 1961},
         "nationality": "Realland", "occupation": "Real Job",
         "address": {"premises": "1", "address_line_1": "Real Street", "postal_code": "LS1 4AP"},
         "links": {"officer": {"appointments": "/officers/RealOfficerId1/appointments"}}},
        {"name": "REALCORP SECRETARIES LIMITED", "officer_role": "corporate-secretary",
         "appointed_on": "2019-02-01", "resigned_on": "2021-03-01",
         "identification": {"registration_number": "04444444", "legal_form": "Limited"},
         "links": {"officer": {"appointments": "/officers/RealOfficerId2/appointments"}}},
    ]}  # fmt: skip
    pscs = {"total_results": 1, "items_per_page": 100, "start_index": 0, "items": [
        {"kind": "individual-person-with-significant-control",
         "name": "Mr Realforename Realsurname",
         "name_elements": {"forename": "Realforename", "surname": "Realsurname"},
         "natures_of_control": ["ownership-of-shares-75-to-100-percent"],
         "notified_on": "2016-04-06", "date_of_birth": {"month": 7, "year": 1961},
         "nationality": "Realland", "country_of_residence": "Realcountry",
         "address": {"postal_code": "LS2 9JT"},
         "links": {"self": f"{base}/persons-with-significant-control/individual/RealPscId"}},
    ]}  # fmt: skip
    statements = {"total_results": 1, "items_per_page": 100, "start_index": 0, "items": [
        {"statement": "psc-details-not-confirmed", "notified_on": "2017-01-01",
         "linked_psc_name": "Realforename Realsurname", "etag": "real-etag"},
    ]}  # fmt: skip
    query = "?items_per_page=100&start_index=0"
    index = []
    for n, (path, body) in enumerate([
        ("officers", officers), ("persons-with-significant-control", pscs),
        ("persons-with-significant-control-statements", statements),
    ], 1):  # fmt: skip
        (directory / f"{n:04d}.json").write_text(json.dumps(body), "utf-8")
        index.append({"request": f"GET {base}/{path}{query}", "status": 200,
                      "body": f"{n:04d}.json"})  # fmt: skip
    (directory / "index.json").write_text(json.dumps(index), "utf-8")


async def test_officers_pscs_and_statements_scrub_and_replay(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    _raw_related(raw)
    out = tmp_path / "out"
    assert scrub(raw, out) == 3
    text = _all_text(out)
    for leaked in ("Real", "REAL", "01234567", "04444444", "LS1 4AP", "LS2 9JT", "1961",
                   "occupation", "country_of_residence", "etag", "linked_psc_name"):  # fmt: skip
        assert leaked not in text, leaked
    replay = Replay(out)
    ch = CompaniesHouse("k", RequestBudget(Limits()), Limits(), "https://ch.test", replay)
    [request] = [e["request"] for e in json.loads((out / "index.json").read_text("utf-8"))][:1]
    number = request.split("/")[2]
    read = await ch.related(number, SUPPLIER)
    # The statement says a PSC wasn't confirmed: still incomplete after the scrub.
    assert read.incomplete
    director, person = read.parties
    assert (director.role, director.birth_month, director.nationality) == (
        "director", "1970-01", "Syntheticland",
    )  # fmt: skip
    assert director.forms == ("SYNTHETIC, Officer 1",)
    assert person.band == ("ownership-of-shares-75-to-100-percent",)
    assert person.forms[0] == "Synthetic Person 2" and person.key.endswith(":psc:syn-psc-3")


async def test_missing_details_stay_missing_and_each_appointment_keeps_its_own_link(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    base = "/company/01234567"
    person = "/officers/RealOfficerId1/appointments"
    officers = {"total_results": 4, "items_per_page": 100, "start_index": 0, "items": [
        {"name": "REALSURNAME, Realforename", "officer_role": "director",
         "date_of_birth": {"month": 7, "year": 1961}, "nationality": "Realland",
         "links": {"self": f"{base}/appointments/RealAppt1", "officer": {"appointments": person}}},
        {"name": "REALSURNAME, Realforename", "officer_role": "secretary",
         "links": {"self": f"{base}/appointments/RealAppt2", "officer": {"appointments": person}}},
        {"name": "REALOTHER, Realname", "officer_role": "director",
         "links": {"self": f"{base}/appointments/RealAppt3"}},
        {"name": "REALCORP NOMINEES LIMITED", "officer_role": "corporate-director",
         "identification": {"registration_number": "04444444", "legal_form": "Realform",
                            "legal_authority": "REALCORP NOMINEES Act", "place_registered":
                            "Real Registry", "country_registered": "Realcountry"},
         "links": {"self": f"{base}/appointments/RealAppt4"}},
    ]}  # fmt: skip
    (raw / "0001.json").write_text(json.dumps(officers), "utf-8")
    index = [{"request": f"GET {base}/officers?items_per_page=100&start_index=0",
              "status": 200, "body": "0001.json"}]  # fmt: skip
    (raw / "index.json").write_text(json.dumps(index), "utf-8")
    out = tmp_path / "out"
    scrub(raw, out)
    text = _all_text(out)
    for leaked in ("Real", "REAL", "04444444", "1961", "legal_authority", "legal_form",
                   "place_registered", "country_registered"):  # fmt: skip
        assert leaked not in text, leaked
    items = json.loads((out / "0001.json").read_text("utf-8"))["items"]
    first, second, other, corporate = items
    assert "date_of_birth" not in second and "nationality" not in second
    assert "date_of_birth" not in other and "nationality" not in other
    assert first["date_of_birth"] and first["nationality"]
    assert "address" not in corporate and set(corporate["identification"]) == {
        "registration_number"
    }
    selfs = [i["links"]["self"] for i in items]
    assert len(set(selfs)) == 4
    assert first["links"]["officer"] == second["links"]["officer"]
    assert "officer" not in other["links"]
