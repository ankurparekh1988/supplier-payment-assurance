"""SPA-19 AC1 and AC2: officers, PSCs and PSC statements read through the shared limits.

Bodies follow the public data API's shape with labelled synthetic people and companies.
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest

from spa.adapters.companies_house import Limits
from spa.app.screening import LookupFailedError, Reason
from tests.unit.test_companies_house_replay import client

SUPPLIER = UUID("00000000-0000-4000-8000-000000001901")
OFFICERS = "/company/01234567/officers"
PSCS = "/company/01234567/persons-with-significant-control"
STATEMENTS = "/company/01234567/persons-with-significant-control-statements"
NO_PSC = {
    "statement": "no-individual-or-entity-with-signficant-control",
    "notified_on": "2016-06-30",
}


def page(items: list[dict[str, Any]], total: int | None = None, start: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {"items": items, "items_per_page": 100, "start_index": start}
    body["total_results"] = len(items) if total is None else total
    return body


def officer(n: int, **kw: object) -> dict[str, Any]:
    return {
        "name": f"SYNTHETIC, Officer {n}", "officer_role": "director", "appointed_on": "2020-01-06",
        "date_of_birth": {"month": 5, "year": 1970}, "nationality": "Syntheticland",
        "links": {"officer": {"appointments": f"/officers/syn-officer-{n}/appointments"}}, **kw,
    }  # fmt: skip


def individual(**kw: object) -> dict[str, Any]:
    return {
        "kind": "individual-person-with-significant-control", "name": "Mr Listed Person Synthetic",
        "name_elements": {"title": "Mr", "forename": "Listed", "middle_name": "Person",
                          "surname": "Synthetic"},
        "natures_of_control": ["ownership-of-shares-25-to-50-percent"],
        "notified_on": "2021-04-06",
        "date_of_birth": {"month": 5, "year": 1970}, "nationality": "Syntheticland",
        "links": {"self": f"{PSCS}/individual/syn-psc-1"},
        **kw,
    }  # fmt: skip


def corporate(**kw: object) -> dict[str, Any]:
    return {
        "kind": "corporate-entity-person-with-significant-control",
        "name": "SYNTHETIC EMBARGO HOLDINGS LIMITED",
        "identification": {"registration_number": "7654321", "legal_form": "Limited"},
        "address": {"postal_code": "ZZ1 1ZZ"},
        "natures_of_control": ["ownership-of-shares-75-to-100-percent"],
        "notified_on": "2016-04-06",
        "links": {"self": f"{PSCS}/corporate-entity/syn-psc-2"},
        **kw,
    }  # fmt: skip


def register(routes: dict[tuple[str, int], object]) -> tuple[httpx.MockTransport, list[str]]:
    """Serve bodies by path and start index; a body that is an int is that status."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("start_index", "0"))
        seen.append(f"{request.url.path}@{start}")
        body = routes.get((request.url.path, start), 404)
        if isinstance(body, int):
            return httpx.Response(body, json={"errors": [{"error": "not-found"}]})
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler), seen


def answers(officers: object, pscs: object, statements: object) -> dict[tuple[str, int], object]:
    return {(OFFICERS, 0): officers, (PSCS, 0): pscs, (STATEMENTS, 0): statements}


async def test_active_officers_and_pscs_are_read_with_their_reported_details() -> None:
    resigned = officer(9, resigned_on="2023-01-01")
    ceased = individual(ceased_on="2022-01-01", links={"self": "/x/syn-psc-9"})
    transport, seen = register(answers(
        page([officer(1), resigned]), page([individual(), corporate(), ceased]), page([]),
    ))  # fmt: skip
    read = await client(transport).related("1234567", SUPPLIER)
    assert not read.incomplete
    assert seen == [f"{OFFICERS}@0", f"{PSCS}@0", f"{STATEMENTS}@0"]
    director, person, company = read.parties
    assert (director.kind, director.key, director.role, director.person) == (
        "OFFICER", "01234567:officer:syn-officer-1", "director", True,
    )  # fmt: skip
    assert (director.birth_month, director.nationality, director.source_date) == (
        "1970-05", "Syntheticland", date(2020, 1, 6),
    )  # fmt: skip
    assert person.forms == ("Mr Listed Person Synthetic", "Listed Person Synthetic")
    assert (person.kind, person.key, person.band) == (
        "PSC", "01234567:psc:syn-psc-1", ("ownership-of-shares-25-to-50-percent",),
    )  # fmt: skip
    assert (company.person, company.company_number, company.postcode) == (
        False,
        "7654321",
        "ZZ1 1ZZ",
    )
    assert company.role == "corporate-entity-person-with-significant-control"


async def test_every_page_is_read_up_to_the_page_limit() -> None:
    first = [officer(n) for n in range(100)]
    second = [officer(n) for n in range(100, 130)]
    transport, seen = register({
        (OFFICERS, 0): page(first, 130), (OFFICERS, 100): page(second, 130, 100),
        (PSCS, 0): page([individual()]), (STATEMENTS, 0): page([]),
    })  # fmt: skip
    read = await client(transport).related("01234567", SUPPLIER)
    assert not read.incomplete and len(read.parties) == 131
    assert seen[:2] == [f"{OFFICERS}@0", f"{OFFICERS}@100"]


async def test_a_register_past_the_page_limit_is_incomplete() -> None:
    transport, _ = register({
        (OFFICERS, 0): page([officer(n) for n in range(100)], 250),
        (PSCS, 0): page([individual()]), (STATEMENTS, 0): page([]),
    })  # fmt: skip
    read = await client(transport, Limits(pages=1)).related("01234567", SUPPLIER)
    assert read.incomplete and len(read.parties) == 101  # what was read is still screened


async def test_a_statement_of_no_registrable_psc_completes_the_check() -> None:
    transport, _ = register(answers(page([officer(1)]), 404, page([NO_PSC])))
    read = await client(transport).related("01234567", SUPPLIER)
    assert not read.incomplete and [p.kind for p in read.parties] == ["OFFICER"]


@pytest.mark.parametrize(
    ("pscs", "statements"),
    [
        (page([]), page([{"statement": "psc-exists-but-not-identified"}])),
        (page([]), page([{"statement": "psc-details-not-confirmed"}])),
        (page([individual(), {"kind": "super-secure-person-with-significant-control",
                              "description": "super-secure-persons-with-significant-control"}]),
         page([])),
        (404, 404),  # neither a PSC nor a statement that there is none
        (page([{"kind": "some-future-kind", "name": "SYNTHETIC"}]), page([])),
    ],
    ids=["exists not identified", "not confirmed", "super-secure", "no evidence", "unknown kind"],
)  # fmt: skip
async def test_a_psc_that_exists_but_cannot_be_screened_is_incomplete(
    pscs: object, statements: object
) -> None:
    transport, _ = register(answers(page([officer(1)]), pscs, statements))
    read = await client(transport).related("01234567", SUPPLIER)
    assert read.incomplete


async def test_a_withdrawn_statement_is_ignored() -> None:
    withdrawn = {"statement": "psc-exists-but-not-identified", "ceased_on": "2019-01-01"}
    transport, _ = register(answers(page([officer(1)]), page([individual()]), page([withdrawn])))
    assert not (await client(transport).related("01234567", SUPPLIER)).incomplete


async def test_a_total_that_moves_between_pages_is_incomplete() -> None:
    transport, _ = register({
        (OFFICERS, 0): page([officer(n) for n in range(100)], 150),
        (OFFICERS, 100): page([officer(n) for n in range(100, 150)], 151, 100),
        (PSCS, 0): page([individual()]), (STATEMENTS, 0): page([]),
    })  # fmt: skip
    assert (await client(transport).related("01234567", SUPPLIER)).incomplete


async def test_an_unnamed_party_is_incomplete() -> None:
    transport, _ = register(answers(page([officer(1, name="")]), page([individual()]), page([])))
    read = await client(transport).related("01234567", SUPPLIER)
    assert read.incomplete and [p.kind for p in read.parties] == ["PSC"]  # the officer is dropped


@pytest.mark.parametrize(
    ("status", "reason"), [(429, Reason.CH_RATE_LIMITED), (502, Reason.CH_UNAVAILABLE)]
)
async def test_a_failed_read_fails_the_whole_check_without_retry(
    status: int, reason: Reason
) -> None:
    transport, seen = register(answers(page([officer(1)]), status, page([])))
    with pytest.raises(LookupFailedError) as caught:
        await client(transport).related("01234567", SUPPLIER)
    assert caught.value.reason is reason
    assert seen == [f"{OFFICERS}@0", f"{PSCS}@0"]
