"""SPA-15 AC3: the Companies House adapter replayed offline from captured exchanges.

Each capture directory holds an ``index.json`` of requests, statuses and body files, as
the adapter's capture writes them. ``synthetic`` is hand-made in the API's shape;
``live`` (searches and profiles) and ``live-related`` (profiles, officers and PSCs) hold
the scrubbed captures of operator development sessions. Failure mapping and the shared
limits use inline transports.
"""

import hashlib
import json
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest

from spa.adapters.companies_house import Capture, CompaniesHouse, Limits, RequestBudget
from spa.app.screening import LookupFailedError, ProfileNotFoundError, Reason

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "screening" / "companies_house"
SUPPLIER = UUID("00000000-0000-4000-8000-000000001501")
KEY = "test-key-not-real"


def _key(method: str, url: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    parts = urlsplit(url)
    return method, parts.path, tuple(sorted(parse_qsl(parts.query)))


class Replay(httpx.AsyncBaseTransport):
    """Serves captured exchanges; any request not captured is a test failure."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.exchanges = {}
        for entry in json.loads((directory / "index.json").read_text("utf-8")):
            method, target = entry["request"].split(" ", 1)
            self.exchanges[_key(method, target)] = (entry["status"], entry["body"])
        self.seen: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        found = self.exchanges.get(_key(request.method, str(request.url)))
        assert found is not None, f"not captured: {request.method} {request.url}"
        status, body = found
        return httpx.Response(status, content=(self.dir / body).read_bytes())


def _texts(directory: Path) -> list[str]:
    return [p.read_text("utf-8") for p in directory.iterdir()]


async def no_sleep(_: float) -> None:
    return None


def client(transport: httpx.AsyncBaseTransport, limits: Limits | None = None) -> CompaniesHouse:
    limits = limits or Limits()
    return CompaniesHouse(
        KEY, RequestBudget(limits, sleep=no_sleep), limits, "https://ch.test", transport
    )


@pytest.fixture
def synthetic() -> Replay:
    return Replay(FIXTURES / "synthetic")


async def test_a_search_reads_every_listed_company_with_basic_auth(synthetic: Replay) -> None:
    found = await client(synthetic).search("Acme Widgets Ltd", SUPPLIER)
    assert [(c.number, c.name, c.status) for c in found.listed] == [
        ("01234567", "ACME WIDGETS LIMITED", "active"),
        ("07654321", "ACME WIDGETS (NORTH) LIMITED", "active"),
        ("04444444", "ACME WIDGETS LIMITED", "dissolved"),
    ]
    assert found.incomplete is False and len(found.digest) == 64
    [request] = synthetic.seen
    assert request.headers["authorization"].startswith("Basic ")
    assert KEY not in str(request.url)


async def test_a_profile_reads_dates_postcode_and_previous_names(synthetic: Replay) -> None:
    profile = await client(synthetic).profile("01234567", SUPPLIER)
    assert (profile.name, profile.status, profile.postcode) == (
        "ACME WIDGETS LIMITED",
        "active",
        "LS1 4AP",
    )
    assert (profile.incorporated_on, profile.dissolved_on) == (date(2010, 1, 4), None)
    assert profile.previous_names == ("ACME WIDGET SUPPLIES LIMITED",)
    body = (FIXTURES / "synthetic" / "0002.json").read_bytes()
    assert profile.digest == hashlib.sha256(body).hexdigest()


async def test_a_dissolved_profile_carries_its_cessation_date(synthetic: Replay) -> None:
    profile = await client(synthetic).profile("04444444", SUPPLIER)
    assert (profile.status, profile.dissolved_on) == ("dissolved", date(2009, 9, 30))


async def test_an_unknown_number_is_not_found(synthetic: Replay) -> None:
    with pytest.raises(ProfileNotFoundError):
        await client(synthetic).profile("09999999", SUPPLIER)


async def test_a_search_stopped_at_its_page_limit_is_incomplete(synthetic: Replay) -> None:
    limits = Limits(pages=2, page_size=2)
    found = await client(synthetic, limits).search("Generic Services Ltd", SUPPLIER)
    assert len(found.listed) == 4 and found.incomplete is True
    assert len(synthetic.seen) == 2


async def test_the_scrubbed_live_capture_replays_a_search_and_a_profile() -> None:
    live = FIXTURES / "live"
    assert (live / "index.json").is_file(), "the scrubbed live capture is missing"
    replay = Replay(live)
    answered = {k for k, (status, _) in replay.exchanges.items() if status in (200, 404)}
    first_pages = [
        dict(query)["q"]
        for (_, path, query), (status, _) in replay.exchanges.items()
        if path == "/search/companies" and dict(query).get("start_index") == "0" and status == 200
    ]
    profiles = [
        (path.rsplit("/", 1)[1], status)
        for (_, path, _), (status, _) in replay.exchanges.items()
        if path.count("/") == 2 and path.startswith("/company/") and status in (200, 404)
    ]
    assert first_pages, "the capture needs an answered search"
    assert any(status == 200 for _, status in profiles), "the capture needs a found profile"
    ch = client(replay)
    for query in first_pages:
        found = await ch.search(query, uuid4())
        assert found.listed, f"a captured search lists no company: {query}"
        for company in found.listed:
            assert company.number.startswith("ZZ") and company.name.startswith("SYNTHETIC ")
    for number, status in profiles:
        if status == 404:
            with pytest.raises(ProfileNotFoundError):
                await ch.profile(number, uuid4())
            continue
        read = await ch.profile(number, uuid4())
        assert read.number == number and read.name.startswith("SYNTHETIC COMPANY ")
        assert read.status and read.postcode == "ZZ1 1ZZ"
    # Every answered exchange was replayed, and nothing uncaptured was asked for.
    assert {_key(r.method, str(r.url)) for r in replay.seen} == answered


async def test_the_scrubbed_live_capture_replays_officers_and_pscs() -> None:
    live = FIXTURES / "live-related"
    replay = Replay(live)
    numbers = sorted(
        {path.split("/")[2] for (_, path, _) in replay.exchanges if path.endswith("/officers")}
    )
    assert numbers, "the capture needs a linked company's officers"
    ch = client(replay)
    for number in numbers:
        read = await ch.related(number, uuid4())
        assert not read.incomplete, f"a captured register reads incomplete: {number}"
        assert read.parties, f"a captured company has no active officer or PSC: {number}"
        for party in read.parties:
            assert party.forms[0].startswith(("SYNTHETIC", "Synthetic")), party.forms
    asked = {_key(r.method, str(r.url)) for r in replay.seen}
    assert asked == {k for k in replay.exchanges if k[1].count("/") == 3}


# --- Failures map to reasons and are never retried ---


def answering(status: int, body: bytes = b"{}") -> tuple[httpx.MockTransport, list[int]]:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, content=body)

    return httpx.MockTransport(handler), calls


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (429, Reason.CH_RATE_LIMITED),
        (500, Reason.CH_UNAVAILABLE),
        (502, Reason.CH_UNAVAILABLE),
        (503, Reason.CH_UNAVAILABLE),
        (401, Reason.CH_UNAVAILABLE),
        (403, Reason.CH_UNAVAILABLE),
    ],
)
async def test_an_error_status_fails_once_without_retry(status: int, reason: Reason) -> None:
    transport, calls = answering(status)
    with pytest.raises(LookupFailedError) as failed:
        await client(transport).search("Acme Widgets Ltd", SUPPLIER)
    assert failed.value.reason is reason and len(calls) == 1
    with pytest.raises(LookupFailedError):
        await client(transport).profile("01234567", SUPPLIER)
    assert len(calls) == 2


async def test_a_timeout_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LookupFailedError) as failed:
        await client(httpx.MockTransport(handler)).profile("01234567", SUPPLIER)
    assert failed.value.reason is Reason.CH_UNAVAILABLE


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"items": "x"}'])
async def test_an_unusable_body_is_unavailable(body: bytes) -> None:
    transport, _ = answering(200, body)
    with pytest.raises(LookupFailedError) as failed:
        await client(transport).search("Acme Widgets Ltd", SUPPLIER)
    assert failed.value.reason is Reason.CH_UNAVAILABLE


async def test_no_key_makes_no_request() -> None:
    transport, calls = answering(200)
    ch = CompaniesHouse(None, RequestBudget(Limits()), Limits(), "https://ch.test", transport)
    with pytest.raises(LookupFailedError) as failed:
        await ch.search("Acme Widgets Ltd", SUPPLIER)
    assert failed.value.reason is Reason.NO_KEY and calls == []


# --- The shared limits ---


async def test_the_per_supplier_cap_stops_that_supplier_only_as_incomplete() -> None:
    limits = Limits(supplier_requests=2)
    budget = RequestBudget(limits, sleep=no_sleep)
    other = uuid4()
    await budget.take(SUPPLIER)
    await budget.take(SUPPLIER)
    with pytest.raises(LookupFailedError) as failed:
        await budget.take(SUPPLIER)
    # A local cap, told apart from Companies House throttling.
    assert failed.value.reason is Reason.CH_INCOMPLETE and not budget.halted
    await budget.take(other)
    assert (budget.used(SUPPLIER), budget.used(other)) == (2, 1)


async def test_a_full_window_waits_for_the_oldest_slot_to_expire() -> None:
    now = [1000.0]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    budget = RequestBudget(Limits(window_requests=2, window_seconds=300), lambda: now[0], sleep)
    await budget.take(uuid4())
    now[0] += 100
    await budget.take(uuid4())
    await budget.take(uuid4())  # waits until the first slot is 300 s old
    assert waits == [200.0]


async def test_later_runs_append_to_the_same_capture(tmp_path: Path) -> None:
    for query in ("Acme Widgets Ltd", "Beta Paving Ltd"):  # two separate processes
        transport, _ = answering(200, b'{"items": [], "total_results": 0}')
        ch = CompaniesHouse(
            KEY, RequestBudget(Limits()), Limits(), "https://ch.test", transport,
            Capture(tmp_path),
        )  # fmt: skip
        await ch.search(query, SUPPLIER)
    index = json.loads((tmp_path / "index.json").read_text("utf-8"))
    assert [e["body"] for e in index] == ["0001.json", "0002.json"]
    assert "Beta" in index[1]["request"] and (tmp_path / "0001.json").is_file()


async def test_the_capture_keeps_the_exchange_but_never_the_key(tmp_path: Path) -> None:
    transport, _ = answering(200, b'{"items": [], "total_results": 0}')
    limits = Limits()
    ch = CompaniesHouse(
        KEY, RequestBudget(limits), limits, "https://ch.test", transport, Capture(tmp_path)
    )
    await ch.search("Acme Widgets Ltd", SUPPLIER)
    [entry] = json.loads((tmp_path / "index.json").read_text("utf-8"))
    assert entry["status"] == 200 and entry["request"].startswith("GET /search/companies?q=")
    assert not any(KEY in text for text in _texts(tmp_path))


# --- A search is complete only when it read every result (R264-03) ---


def pages(*bodies: object) -> tuple[httpx.MockTransport, list[str]]:
    """Answer successive requests with these bodies; an int is a bare status."""
    seen: list[str] = []
    queue = list(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = queue.pop(0)
        if isinstance(body, int):
            return httpx.Response(body, content=b"{}")
        return httpx.Response(200, content=json.dumps(body).encode())

    return httpx.MockTransport(handler), seen


def item(number: object, title: object = "ACME WIDGETS LIMITED") -> dict[str, object]:
    return {"company_number": number, "title": title, "company_status": "active"}


async def test_a_complete_exact_search_is_complete() -> None:
    transport, _ = pages({"items": [item("01234567")], "total_results": 1})
    found = await client(transport).search("Acme Widgets Ltd", SUPPLIER)
    assert found.incomplete is False and [c.number for c in found.listed] == ["01234567"]


@pytest.mark.parametrize(
    ("bodies", "why"),
    [
        (({"items": [item("01234567")], "total_results": 2},), "fewer rows than advertised"),
        (({"items": [item("01234567"), item(None)], "total_results": 2},), "an unusable row"),
        (({"items": [item("01234567"), item("12-34")], "total_results": 2},), "a bad number"),
        (({"items": [item("01234567")]},), "no total"),
        (({"items": [item("01234567")], "total_results": True},), "a non-integer total"),
        (
            ({"items": [item("01234567"), item("07654321", "B LTD")], "total_results": 3}, 404),
            "a missing next page",
        ),
        (
            ({"items": [item("01234567"), item("07654321", "B LTD")], "total_results": 3},
             {"items": [], "total_results": 3}),
            "an empty next page",
        ),
    ],
)  # fmt: skip
async def test_a_search_that_cannot_prove_it_read_everything_is_incomplete(
    bodies: tuple[object, ...], why: str
) -> None:
    transport, _ = pages(*bodies)
    found = await client(transport, Limits(page_size=2)).search("Acme Widgets Ltd", SUPPLIER)
    assert found.incomplete is True, why
    assert "01234567" in [c.number for c in found.listed]  # still evidence for an operator


def dissolved(number: str, title: str) -> dict[str, object]:
    return {"company_number": number, "title": title, "company_status": "dissolved"}


A = dissolved("01000001", "ACME WIDGETS (NORTH) LIMITED")
B = item("01000002")
C = dissolved("01000003", "ACME WIDGETS HOLDINGS LIMITED")


@pytest.mark.parametrize(
    ("bodies", "why"),
    [
        (({"items": [A, B], "total_results": 3}, {"items": [B], "total_results": 3}),
         "a repeated row fills the advertised count"),
        (({"items": [A, B], "total_results": 4}, {"items": [C], "total_results": 3}),
         "the advertised total changed between pages"),
    ],
)  # fmt: skip
async def test_completeness_counts_distinct_companies_against_one_total(
    bodies: tuple[object, ...], why: str
) -> None:
    transport, _ = pages(*bodies)
    found = await client(transport, Limits(page_size=2)).search("Acme Widgets Ltd", SUPPLIER)
    assert found.incomplete is True, why
    assert "01000002" in [c.number for c in found.listed]  # kept for an operator


async def test_three_distinct_companies_under_a_steady_total_are_complete() -> None:
    transport, _ = pages({"items": [A, B], "total_results": 3}, {"items": [C], "total_results": 3})
    found = await client(transport, Limits(page_size=2)).search("Acme Widgets Ltd", SUPPLIER)
    assert found.incomplete is False
    assert [c.number for c in found.listed] == ["01000001", "01000002", "01000003"]


async def test_numbers_are_canonical_in_search_and_profile() -> None:
    transport, seen = pages(
        {"items": [item("1234567")], "total_results": 1},
        {"company_number": "01234567", "company_name": "ACME WIDGETS LIMITED"},
    )
    ch = client(transport)
    assert [c.number for c in (await ch.search("Acme", SUPPLIER)).listed] == ["01234567"]
    assert (await ch.profile("1234567", SUPPLIER)).number == "01234567"
    assert seen[1].endswith("/company/01234567")


@pytest.mark.parametrize("returned", ["07654321", None, "sc123456x"])
async def test_a_profile_for_any_other_number_is_unavailable(returned: object) -> None:
    transport, _ = pages({"company_number": returned, "company_name": "ACME WIDGETS LIMITED"})
    with pytest.raises(LookupFailedError) as failed:
        await client(transport).profile("01234567", SUPPLIER)
    assert failed.value.reason is Reason.CH_UNAVAILABLE


# --- A 429 stops every later request; lower limits are honoured (R264-05) ---


async def test_after_a_429_no_further_request_is_sent() -> None:
    transport, seen = pages(429)
    ch = client(transport)
    with pytest.raises(LookupFailedError) as first:
        await ch.search("Acme Widgets Ltd", SUPPLIER)
    for call in (ch.search("Beta Paving Ltd", uuid4()), ch.profile("01234567", uuid4())):
        with pytest.raises(LookupFailedError) as later:
            await call
        assert later.value.reason is Reason.CH_RATE_LIMITED
    assert first.value.reason is Reason.CH_RATE_LIMITED and len(seen) == 1


async def test_lower_page_limits_are_honoured() -> None:
    full = {"items": [item("01234567"), item("07654321", "B LTD")], "total_results": 9}
    transport, seen = pages(full, full, full)
    found = await client(transport, Limits(pages=2, page_size=2)).search("Acme", SUPPLIER)
    assert len(seen) == 2 and found.incomplete is True
    assert all("items_per_page=2" in url for url in seen)
