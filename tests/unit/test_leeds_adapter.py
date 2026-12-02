"""The Leeds adapter against an in-process transport: no request leaves the machine."""

import asyncio
import contextlib
import gzip
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from spa.adapters.councils import leeds
from spa.adapters.councils.leeds import (
    CATALOGUE_URL,
    LeedsSource,
    download_resource,
    period_name,
)
from spa.app.ingest import Download, IngestFailedError, NotModified, Observation, Reason
from tests.ingest_fixtures import month

SEPTEMBER = date(2026, 9, 1)
CSV_URL = "https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv"
BODY = month(3)


def catalogue(**changes: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": "2gpp0",
        "name": "2gpp0",
        "license_title": "Open Government Licence v3",
        "organization": {"title": "Leeds City Council"},
        "resources": [
            {"id": "jg3", "name": "September 2026", "url": CSV_URL},
            {
                "id": "pdf",
                "name": "September 2026",
                "url": "https://datamillnorth.org/download/2gpp0/pdf/spending_2026_09.pdf",
            },
            {
                "id": "396",
                "name": "August 2026",
                "url": "https://datamillnorth.org/download/2gpp0/396/spending_2026_08.csv",
            },
        ],
    }
    result.update(changes)
    return {"success": True, "result": result}


Handler = Callable[[httpx.Request], httpx.Response]


class Site:
    """Serves the catalogue and the CSV; tests override either."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.catalogue: Handler = lambda _: httpx.Response(200, json=catalogue())
        self.csv: Handler = lambda _: httpx.Response(200, content=BODY, headers={"ETag": '"v1"'})
        self.other: Handler = lambda _: httpx.Response(404)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == CATALOGUE_URL:
            return self.catalogue(request)
        if url == CSV_URL:
            return self.csv(request)
        return self.other(request)


class Waits:
    def __init__(self) -> None:
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)


def source(site: Site, waits: Waits | None = None) -> LeedsSource:
    return LeedsSource(httpx.MockTransport(site), sleep=waits or Waits(), clock=lambda: 0.0)


async def fetch(site: Site, conditional: Observation | None = None) -> Download | NotModified:
    return await source(site).fetch(SEPTEMBER, conditional)


async def refused(site: Site, conditional: Observation | None = None) -> Reason:
    with pytest.raises(IngestFailedError) as caught:
        await fetch(site, conditional)
    return caught.value.reason


def test_period_names_are_english_whatever_the_locale() -> None:
    assert period_name(date(2026, 9, 1)) == "September 2026"
    assert period_name(date(2025, 12, 1)) == "December 2025"


async def test_the_month_csv_is_found_and_downloaded() -> None:
    site = Site()
    fetched = await fetch(site)
    assert isinstance(fetched, Download)
    assert (fetched.resource_name, fetched.url, fetched.body) == ("September 2026", CSV_URL, BODY)
    assert fetched.sha256 == hashlib.sha256(BODY).hexdigest()
    assert fetched.etag == '"v1"'
    assert [str(r.url) for r in site.requests] == [CATALOGUE_URL, CSV_URL]
    for request in site.requests:
        assert request.headers["Accept-Encoding"] == "identity"
        assert "If-None-Match" not in request.headers


@pytest.mark.parametrize(
    "url",
    [
        "https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv",
        "https://datamillnorth.org/download/2gpp0/27d97035-6295-4596-9d0c-3640bdf2df41/s.csv",
    ],
)
def test_dataset_download_urls_are_allowed(url: str) -> None:
    assert download_resource(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "http://datamillnorth.org/download/2gpp0/jg3/a.csv",  # downgrade
        "https://evil.example/download/2gpp0/jg3/a.csv",  # other host
        "https://cdn.datamillnorth.org/download/2gpp0/jg3/a.csv",  # subdomain
        "https://datamillnorth.org.evil.example/download/2gpp0/jg3/a.csv",
        "https://user:pw@datamillnorth.org/download/2gpp0/jg3/a.csv",  # userinfo
        "https://datamillnorth.org:443/download/2gpp0/jg3/a.csv",  # explicit port
        "https://datamillnorth.org:8443/download/2gpp0/jg3/a.csv",
        "https://104.18.0.1/download/2gpp0/jg3/a.csv",  # IP literal
        "https://datamillnorth.org/download/2gpp0/jg3/a.csv?x=1",  # query
        "https://datamillnorth.org/download/2gpp0/jg3/a.csv#f",  # fragment
        "https://datamillnorth.org/download/2gpp0/jg3/%2e%2e/a.csv",  # encoded dots
        "https://datamillnorth.org/download/2gpp0/jg3%2Fx/a.csv",  # encoded slash
        "https://datamillnorth.org/download/2gpp0/jg3\\..\\a.csv",  # backslash
        "https://datamillnorth.org/download/2gpp0/jg3/../a.csv",  # dot segment
        "https://datamillnorth.org/download/2gpp0/jg3/a..csv",
        "https://datamillnorth.org/download/other/jg3/a.csv",  # another dataset
        "https://datamillnorth.org/api/action/package_show?id=2gpp0",
        "https://datamillnorth.org/download/2gpp0/jg3/a.pdf",
        "https://[::1/download/2gpp0/jg3/a.csv",  # unparseable (urlsplit raises)
        " https://datamillnorth.org/download/2gpp0/jg3/a.csv",  # leading space
        "https://datamillnorth.org/download/2gpp0/jg3/a.csv\n",  # trailing newline
        "https://datamillnorth.org/download/2gpp0/jg3/a\t.csv",  # tab
        "https://datamillnorth.org/download/2gpp0/jg3/\u00e9.csv",  # non-ASCII
        "",
    ],
)
def test_anything_else_is_refused(url: str) -> None:
    assert download_resource(url) is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"id": "other"}, Reason.CATALOGUE_INVALID),
        ({"license_title": "Some Other Licence"}, Reason.LICENCE_CHANGED),
        ({"organization": {"title": "Another Council"}}, Reason.PUBLISHER_CHANGED),
        ({"resources": []}, Reason.RESOURCE_NOT_FOUND),
        ({"resources": "nope"}, Reason.CATALOGUE_INVALID),
    ],
)
async def test_the_catalogue_is_checked(changes: dict[str, Any], reason: Reason) -> None:
    site = Site()
    site.catalogue = lambda _: httpx.Response(200, json=catalogue(**changes))
    assert await refused(site) is reason


async def test_two_csvs_for_one_month_are_ambiguous() -> None:
    site = Site()
    doubled = catalogue()["result"]["resources"] + [
        {
            "id": "x9",
            "name": "September 2026",
            "url": "https://datamillnorth.org/download/2gpp0/x9/b.csv",
        }
    ]
    site.catalogue = lambda _: httpx.Response(200, json=catalogue(resources=doubled))
    assert await refused(site) is Reason.RESOURCE_AMBIGUOUS


@pytest.mark.parametrize(
    "resource",
    [
        {"id": "other", "name": "September 2026", "url": CSV_URL},  # id doesn't match
        {
            "id": "jg3",
            "name": "September 2026",
            "url": "https://evil.example/download/2gpp0/jg3/a.csv",
        },
        # No id and a refused URL: two absences must not count as a match.
        {"name": "September 2026", "url": "https://evil.example/a.csv"},
        {"name": "September 2026", "url": CSV_URL},  # no id
        {"id": "", "name": "September 2026", "url": CSV_URL},
    ],
)
async def test_a_listed_url_must_be_the_resources_own(resource: dict[str, str]) -> None:
    site = Site()
    site.catalogue = lambda _: httpx.Response(200, json=catalogue(resources=[resource]))
    assert await refused(site) is Reason.URL_REFUSED
    assert len(site.requests) == 1  # never requested


@pytest.mark.parametrize(
    "respond",
    [
        lambda: httpx.Response(200, content=b"not json"),
        lambda: httpx.Response(200, json={"success": False, "result": {}}),
        lambda: httpx.Response(200, json=[1, 2]),
        lambda: httpx.Response(200, content=b"[" * 200_000),  # nesting past the parser
    ],
)
async def test_an_invalid_catalogue_is_refused(respond: Callable[[], httpx.Response]) -> None:
    site = Site()
    site.catalogue = lambda _: respond()
    assert await refused(site) is Reason.CATALOGUE_INVALID


async def test_an_oversized_catalogue_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leeds, "MAX_CATALOGUE_BYTES", 100)
    assert await refused(Site()) is Reason.LIMIT_EXCEEDED


async def test_a_catalogue_redirect_elsewhere_is_refused() -> None:
    site = Site()
    other = "https://datamillnorth.org/api/action/package_show?id=other"
    site.catalogue = lambda _: httpx.Response(302, headers={"Location": other})
    assert await refused(site) is Reason.URL_REFUSED
    assert [str(r.url) for r in site.requests] == [CATALOGUE_URL]


async def test_a_download_redirect_within_the_dataset_is_followed() -> None:
    site = Site()
    moved = "https://datamillnorth.org/download/2gpp0/jg3/moved.csv"
    site.csv = lambda _: httpx.Response(302, headers={"Location": "moved.csv"})
    site.other = lambda r: (
        httpx.Response(200, content=BODY) if str(r.url) == moved else (httpx.Response(404))
    )
    fetched = await fetch(site)
    assert isinstance(fetched, Download) and fetched.body == BODY
    assert str(site.requests[-1].url) == moved


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/x.csv",  # off host
        "/api/action/package_show?id=2gpp0",  # same host, outside the dataset
        "../../other/jg3/a.csv",  # relative, out of the dataset
        "http://datamillnorth.org/download/2gpp0/jg3/a.csv",  # downgrade
        "https://datamillnorth.org:8443/download/2gpp0/jg3/a.csv",
    ],
)
async def test_a_download_redirect_elsewhere_is_refused_before_it_is_requested(
    location: str,
) -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(302, headers={"Location": location})
    assert await refused(site) is Reason.URL_REFUSED
    assert len(site.requests) == 2  # catalogue and the first download only


async def test_redirects_are_bounded() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(302, headers={"Location": CSV_URL})
    assert await refused(site) is Reason.TOO_MANY_REDIRECTS


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (lambda: httpx.Response(206, content=BODY[:10]), Reason.PARTIAL_CONTENT),
        (lambda: httpx.Response(500), Reason.UNEXPECTED_STATUS),
        (lambda: httpx.Response(404), Reason.UNEXPECTED_STATUS),
        (
            lambda: httpx.Response(
                200, content=gzip.compress(BODY), headers={"Content-Encoding": "gzip"}
            ),
            Reason.CONTENT_ENCODING,
        ),
        (
            lambda: httpx.Response(
                200, content=BODY, headers={"Content-Length": str(len(BODY) + 5)}
            ),
            Reason.LENGTH_MISMATCH,
        ),
        (lambda: httpx.Response(200, content=b""), Reason.LENGTH_MISMATCH),
        (
            lambda: httpx.Response(200, content=BODY, headers={"Content-Length": "+12"}),
            Reason.LENGTH_MISMATCH,
        ),
    ],
)
async def test_unusable_responses_are_refused(
    respond: Callable[[], httpx.Response], reason: Reason
) -> None:
    site = Site()
    site.csv = lambda _: respond()
    assert await refused(site) is reason


async def test_the_body_cap_holds_without_a_length(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leeds, "MAX_BODY_BYTES", 64)

    async def chunks() -> Any:
        for _ in range(10):
            yield b"x" * 32

    site = Site()
    site.csv = lambda _: httpx.Response(200, content=chunks())
    assert await refused(site) is Reason.LIMIT_EXCEEDED


async def test_a_declared_length_over_the_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leeds, "MAX_BODY_BYTES", 64)
    assert await refused(Site()) is Reason.LIMIT_EXCEEDED


async def test_throttling_is_retried_honouring_retry_after_within_bounds() -> None:
    site, waits = Site(), Waits()
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "5"}),
            httpx.Response(503, headers={"Retry-After": "100000"}),
            httpx.Response(200, content=BODY),
        ]
    )
    site.csv = lambda _: next(answers)
    fetched = await source(site, waits).fetch(SEPTEMBER, None)
    assert isinstance(fetched, Download)
    assert 5.0 in waits.slept
    assert 60.0 in waits.slept  # clamped
    assert max(waits.slept) <= 60.0


async def test_an_http_date_retry_after_is_understood() -> None:
    site, waits = Site(), Waits()
    answers = iter(
        [
            httpx.Response(503, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}),
            httpx.Response(200, content=BODY),
        ]
    )
    site.csv = lambda _: next(answers)
    assert isinstance(await source(site, waits).fetch(SEPTEMBER, None), Download)
    assert max(waits.slept) <= 60.0  # a past date waits only the backoff


async def test_retries_are_bounded() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(503)
    assert await refused(site) is Reason.UNAVAILABLE
    assert len(site.requests) == 1 + leeds.MAX_ATTEMPTS


async def test_connection_errors_are_retried_then_reported() -> None:
    site = Site()

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    site.csv = broken
    assert await refused(site) is Reason.UNAVAILABLE


async def test_requests_in_a_run_are_paced() -> None:
    site, waits = Site(), Waits()
    await source(site, waits).fetch(SEPTEMBER, None)
    assert waits.slept == [leeds.MIN_INTERVAL_SECONDS]  # the clock never moved


async def test_the_whole_fetch_has_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leeds, "BUDGET_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json=catalogue())

    transport = httpx.MockTransport(slow)
    with pytest.raises(IngestFailedError) as caught:
        await LeedsSource(transport, sleep=Waits()).fetch(SEPTEMBER, None)
    assert caught.value.reason is Reason.TIMEOUT


async def test_no_cookie_is_carried_between_requests() -> None:
    site = Site()
    site.catalogue = lambda _: httpx.Response(
        200, json=catalogue(), headers={"Set-Cookie": "track=1; Domain=datamillnorth.org"}
    )
    await fetch(site)
    assert "cookie" not in site.requests[1].headers


def test_the_client_ignores_ambient_proxies_and_credentials() -> None:
    client = LeedsSource()._client()
    assert client.trust_env is False
    assert client.follow_redirects is False


# --- Conditional requests (R27-M02) ---


def observed(url: str = CSV_URL, etag: str | None = '"v1"') -> Observation:
    return Observation(url, etag, uuid4())


async def test_a_strong_etag_for_the_same_url_is_sent_and_a_304_maps_to_its_version() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(304, headers={"ETag": '"v1"'})
    seen = observed()
    result = await fetch(site, seen)
    assert isinstance(result, NotModified)
    assert result.manifest_id == seen.manifest_id
    assert site.requests[-1].headers["If-None-Match"] == '"v1"'
    assert "If-Modified-Since" not in site.requests[-1].headers


@pytest.mark.parametrize(
    "seen",
    [
        observed(etag='W/"v1"'),  # weak
        observed(etag=None),  # none
        observed(url="https://datamillnorth.org/download/2gpp0/old/spending_2026_09.csv"),
    ],
)
async def test_otherwise_the_request_is_unconditional(seen: Observation) -> None:
    site = Site()
    assert isinstance(await fetch(site, seen), Download)
    assert "If-None-Match" not in site.requests[-1].headers


async def test_an_unsolicited_304_is_refused() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(304)
    assert await refused(site) is Reason.UNEXPECTED_STATUS


async def test_failures_carry_no_response_content() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(500, content=json.dumps({"secret": "x"}).encode())
    with pytest.raises(IngestFailedError) as caught:
        await fetch(site)
    assert "secret" not in str(caught.value)
    assert caught.value.status == 500


async def test_oversized_validators_are_dropped_not_stored() -> None:
    site = Site()
    headers = {"ETag": '"' + "e" * 300 + '"', "Last-Modified": "x" * 65}
    site.csv = lambda _: httpx.Response(200, content=BODY, headers=headers)
    fetched = await fetch(site)
    assert isinstance(fetched, Download)
    assert (fetched.etag, fetched.last_modified) == (None, None)


@pytest.mark.parametrize(
    "value",
    [
        "\u0661\u0662",  # digits that str.isdigit accepts and float refuses
        "9" * 80,  # over the length bound
        "Wed, 99 Foo 2015 07:28:00 GMT",
        "",
    ],
)
def test_a_malformed_retry_after_waits_only_the_backoff(value: str) -> None:
    assert leeds._retry_after(value, datetime.now(UTC)) == 0.0


@pytest.mark.parametrize(
    "location",
    [
        "https://datamillnorth.org/download/2gpp0/jg3/a b.csv",  # whitespace
        "https://datamillnorth.org/download/2gpp0/jg3/a.csv\r\nX: y",  # control
        "https://[::1/download/2gpp0/jg3/a.csv",  # unparseable
    ],
)
async def test_a_malformed_redirect_is_never_requested(location: str) -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(302, headers={"Location": location})
    # Refused by this adapter, or by httpx itself as a protocol error (retried, then
    # reported unavailable); either way the run fails and the target is never asked.
    assert await refused(site) in {Reason.URL_REFUSED, Reason.UNAVAILABLE}
    assert {str(r.url) for r in site.requests} == {CATALOGUE_URL, CSV_URL}


async def test_a_result_after_the_budget_is_refused_even_if_cancellation_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leeds, "BUDGET_SECONDS", 0.05)
    site = Site()

    class Stubborn(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            # A transport that ignores cancellation and answers late.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.2)
            return site(request)

    with pytest.raises(IngestFailedError) as caught:
        await LeedsSource(Stubborn(), sleep=Waits()).fetch(SEPTEMBER, None)
    assert caught.value.reason is Reason.TIMEOUT


# --- Validators belong to one representation (R28-01) ---

MOVED = "https://datamillnorth.org/download/2gpp0/jg3/moved.csv"
CHANGED = month(4)


def _redirecting(site: Site, moved: Handler) -> None:
    site.csv = lambda _: httpx.Response(302, headers={"Location": MOVED})
    site.other = lambda r: moved(r) if str(r.url) == MOVED else httpx.Response(404)


async def test_a_validator_is_never_forwarded_to_a_redirect_target() -> None:
    site = Site()
    # B answers with the same tag A had, for different bytes.
    _redirecting(site, lambda _: httpx.Response(200, content=CHANGED, headers={"ETag": '"v1"'}))
    fetched = await fetch(site, observed())
    assert isinstance(fetched, Download)
    assert site.requests[1].headers["If-None-Match"] == '"v1"'  # to A, the observed URL
    assert "If-None-Match" not in site.requests[2].headers  # never to B
    assert (fetched.url, fetched.effective_url, fetched.body) == (CSV_URL, MOVED, CHANGED)


async def test_a_304_from_a_redirect_target_is_unsolicited() -> None:
    site = Site()
    _redirecting(site, lambda _: httpx.Response(304, headers={"ETag": '"v1"'}))
    assert await refused(site, observed()) is Reason.UNEXPECTED_STATUS


def _hops(*responses: httpx.Response) -> Handler:
    # Answers successive requests to one URL in turn.
    queue = list(responses)
    return lambda _: queue.pop(0)


async def test_a_304_after_a_redirect_back_to_the_observed_url_is_unsolicited() -> None:
    site = Site()  # A -> B -> A, and A then answers 304 to the unconditional request
    site.csv = _hops(
        httpx.Response(302, headers={"Location": MOVED}),
        httpx.Response(304, headers={"ETag": '"v1"'}),
    )
    site.other = lambda r: (
        httpx.Response(302, headers={"Location": CSV_URL})
        if str(r.url) == MOVED
        else httpx.Response(404)
    )
    assert await refused(site, observed()) is Reason.UNEXPECTED_STATUS
    urls = [str(r.url) for r in site.requests]
    assert urls[1:] == [CSV_URL, MOVED, CSV_URL]
    assert site.requests[1].headers["If-None-Match"] == '"v1"'
    assert "If-None-Match" not in site.requests[2].headers
    assert "If-None-Match" not in site.requests[3].headers


async def test_a_304_after_a_self_redirect_is_unsolicited() -> None:
    site = Site()  # A -> A
    site.csv = _hops(
        httpx.Response(302, headers={"Location": CSV_URL}),
        httpx.Response(304, headers={"ETag": '"v1"'}),
    )
    assert await refused(site, observed()) is Reason.UNEXPECTED_STATUS
    assert [str(r.url) for r in site.requests][1:] == [CSV_URL, CSV_URL]
    assert site.requests[1].headers["If-None-Match"] == '"v1"'
    assert "If-None-Match" not in site.requests[2].headers


async def test_a_304_after_a_retry_of_the_conditional_request_is_accepted() -> None:
    site = Site()  # a retry is the same request to the same URL, validator included
    site.csv = _hops(httpx.Response(503), httpx.Response(304, headers={"ETag": '"v1"'}))
    seen = observed()
    result = await fetch(site, seen)
    assert isinstance(result, NotModified) and result.manifest_id == seen.manifest_id
    assert all(r.headers["If-None-Match"] == '"v1"' for r in site.requests[1:])


async def test_an_observation_from_a_redirect_target_makes_the_next_request_unconditional() -> None:
    site = Site()
    assert isinstance(await fetch(site, observed(url=MOVED)), Download)
    assert "If-None-Match" not in site.requests[-1].headers


async def test_a_304_without_a_tag_keeps_the_tag_that_was_sent() -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(304)
    seen = observed()
    result = await fetch(site, seen)
    assert isinstance(result, NotModified)
    assert (result.url, result.etag, result.manifest_id) == (CSV_URL, '"v1"', seen.manifest_id)


@pytest.mark.parametrize("returned", ['"v2"', 'W/"v1"', "*", "v1", '"v1", "v2"'])
async def test_a_304_with_another_tag_is_refused(returned: str) -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(304, headers={"ETag": returned})
    assert await refused(site, observed()) is Reason.VALIDATOR_MISMATCH


@pytest.mark.parametrize("etag", ["*", "v1", '"v1', '"v1", "v2"', '"a b"', '""x'])
async def test_a_malformed_or_wildcard_tag_is_never_sent(etag: str) -> None:
    site = Site()
    assert isinstance(await fetch(site, observed(etag=etag)), Download)
    assert "If-None-Match" not in site.requests[-1].headers


@pytest.mark.parametrize(("sent", "kept"), [("v1", None), ("*", None), ('W/"v1"', 'W/"v1"')])
async def test_only_well_formed_tags_are_recorded(sent: str, kept: str | None) -> None:
    site = Site()
    site.csv = lambda _: httpx.Response(200, content=BODY, headers={"ETag": sent})
    fetched = await fetch(site)
    assert isinstance(fetched, Download) and fetched.etag == kept
