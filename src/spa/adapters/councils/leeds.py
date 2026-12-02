"""Leeds City Council "Council spending" on Data Mill North (dataset ``2gpp0``).

The only module that talks to Data Mill North. It reads the fixed catalogue entry,
picks the one CSV resource named for the period, and downloads it. Every URL is
checked before it is requested, including each redirect target: the catalogue must be
exactly its fixed URL, and a download must stay inside the dataset's own download
path on the exact host. Responses are bounded and must arrive complete and
unencoded; the body is held in memory, hashed once complete, and never written anywhere.

A conditional request is scoped to one representation: ``If-None-Match`` is sent only
to the exact URL that answered the last successful run, only with a strong entity tag,
and never to a redirect target. A ``304`` is accepted only as the answer to a request
that actually carried that tag, so never after a redirect, even one back to the same URL.

Requests within one run are at least a second apart, a few transient failures are
retried, and one monotonic budget covers the whole fetch. This is an application
egress rule for this adapter, not a network firewall.
"""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

import httpx

from spa.app.ingest import (
    Download,
    IngestFailedError,
    Licence,
    NotModified,
    Observation,
    Reason,
    SourceSpec,
)

HOST: Final = "datamillnorth.org"
DATASET: Final = "2gpp0"
CATALOGUE_URL: Final = f"https://{HOST}/api/action/package_show?id={DATASET}"
DATASET_PAGE: Final = f"https://{HOST}/dataset/council-spending-2gpp0"
PUBLISHER: Final = "Leeds City Council"
LICENCE_TITLE: Final = "Open Government Licence v3"
"""The catalogue's ``license_title``, as observed on 2026-12-01. Anything else fails."""

HEADER: Final = (
    "Organisation Code",
    "Organisation Label",
    "Effective Date",
    "Organisational Unit",
    "Service Division Label",
    "Category Internal Name",
    "Purpose",
    "Detailed Expenditure Code",
    "Payment Date",
    "Transaction Number",
    "Irrecoverable VAT Amount",
    "Amount",
    "Capital Or Revenue",
    "Beneficiary Name",
    "Procurement Card",
)
"""The pinned header (September 2026 layout). Another layout is another adapter version."""

SPEC: Final = SourceSpec(
    source="leeds-spending",
    adapter_version="leeds/1",
    header=HEADER,
    licence=Licence(
        licence="OGL-UK-3.0",
        evidence_url=DATASET_PAGE,
        attribution=(
            "Council spending, (c) Leeds City Council, [year], "
            f"{DATASET_PAGE}. This information is licensed under the terms of the Open "
            "Government Licence."
        ),
        publisher_statement=(
            '"we will now be publishing ALL transactions (note; areas may be redacted as they '
            'may be commercially sensitive or there may be data protection issues)" '
            "(Leeds City Council, dataset notes)"
        ),
    ),
)

MAX_CATALOGUE_BYTES: Final = 1 << 20
MAX_BODY_BYTES: Final = 32 << 20
MAX_REDIRECTS: Final = 3
MAX_ATTEMPTS: Final = 3
BUDGET_SECONDS: Final = 120.0
MIN_INTERVAL_SECONDS: Final = 1.0
MAX_RETRY_AFTER_SECONDS: Final = 60.0
_MAX_ETAG = 256
_MAX_LAST_MODIFIED = 64
_MAX_URL = 2048

_MONTHS: Final = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_DOWNLOAD_PATH = re.compile(
    rf"/download/{DATASET}/(?P<resource>[A-Za-z0-9-]{{1,64}})/"
    r"(?P<file>[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.csv)"
)
# RFC 9110 entity-tag, ASCII only: one quoted tag, optionally weak. No list, no "*".
_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{0,250}"')
_DIGITS = re.compile(r"[0-9]{1,15}")
_RETRY_STATUSES = frozenset({429, 503})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def period_name(period: date) -> str:
    """Return the catalogue's name for a month, independent of the locale.

    Args:
        period (date): Any day of the month.

    Returns:
        str: For example ``September 2026``.
    """
    return f"{_MONTHS[period.month - 1]} {period.year}"


def download_resource(url: str) -> str | None:
    """Return the resource id a download URL names, or None if the URL isn't allowed.

    Allowed: ``https://datamillnorth.org/download/2gpp0/<resource>/<file>.csv`` exactly.
    No userinfo, port, query, fragment, percent-encoding, backslash or dot segment.

    Args:
        url (str): An absolute URL.

    Returns:
        str | None: The resource id, or None.
    """
    if not _plain(url) or "%" in url or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != HOST or parts.query or parts.fragment:
        return None
    match = _DOWNLOAD_PATH.fullmatch(parts.path)
    if match is None or ".." in match["file"]:
        return None
    return match["resource"]


def _plain(url: object) -> bool:
    # Visible ASCII only: no whitespace or control character that a parser might strip
    # or split differently from the server.
    return (
        isinstance(url, str)
        and 0 < len(url) <= _MAX_URL
        and all("\x21" <= c <= "\x7e" for c in url)
    )


def strong_etag(value: str | None) -> str | None:
    """Return ``value`` if it is one valid, strong entity tag, else None.

    Args:
        value (str | None): A header value.

    Returns:
        str | None: The tag, quotes included; never a weak tag, a list or ``*``.
    """
    if value is None or value.startswith("W/") or not _ENTITY_TAG.fullmatch(value):
        return None
    return value


def _catalogue_allowed(url: str) -> bool:
    return url == CATALOGUE_URL


def _download_allowed(url: str) -> bool:
    return download_resource(url) is not None


def _retry_after(value: str | None, now: datetime) -> float:
    if value is None or len(value) > 64:
        return 0.0
    value = value.strip()
    seconds: float
    if _DIGITS.fullmatch(value):
        seconds = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError, IndexError):
            return 0.0
        if when.tzinfo is None:
            return 0.0
        seconds = (when - now).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _bounded_header(response: httpx.Response, name: str, limit: int) -> str | None:
    # Recorded as metadata only; an oversized value is dropped, never truncated.
    value = response.headers.get(name)
    return value if value is not None and len(value) <= limit else None


def _entity_tag(response: httpx.Response) -> str | None:
    # Kept only when it is one well-formed tag (strong or weak); otherwise dropped.
    value = _bounded_header(response, "ETag", _MAX_ETAG)
    return value if value is not None and _ENTITY_TAG.fullmatch(value) else None


@dataclass(frozen=True, slots=True)
class _Got:
    body: bytes
    response: httpx.Response
    effective_url: str
    validator: str | None  # the If-None-Match the final request actually carried


class LeedsSource:
    """Finds and fetches one month of Leeds spending."""

    spec = SPEC

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure the client.

        Args:
            transport (httpx.AsyncBaseTransport | None): A test transport; None for the
                real network.
            sleep (Callable[[float], Awaitable[None]]): Waits between requests.
            clock (Callable[[], float]): Monotonic seconds, for pacing.
        """
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    async def fetch(self, period: date, conditional: Observation | None) -> Download | NotModified:
        """Fetch the period's CSV, conditionally only when the observation allows it.

        A conditional request is sent only if the observation's URL (the URL that
        answered last time) is exactly the URL now listed, and its ETag is one strong
        entity tag; only ``If-None-Match`` is sent, and only on the first hop. A result
        that arrives after the budget has run out is refused, even if a transport
        swallowed the cancellation.

        Args:
            period (date): First day of the month.
            conditional (Observation | None): The last successful observation, or None.

        Returns:
            Download | NotModified: The body, or the observed version unchanged.

        Raises:
            IngestFailedError: For any refusal, limit, status or network failure.
        """
        try:
            async with asyncio.timeout(BUDGET_SECONDS) as budget, self._client() as client:
                name, url = await self._resource(client, period)
                etag = None
                if conditional is not None and conditional.url == url:
                    etag = strong_etag(conditional.etag)
                result = await self._download(client, name, url, etag, conditional)
        except TimeoutError:
            raise IngestFailedError(Reason.TIMEOUT) from None
        if budget.expired():
            raise IngestFailedError(Reason.TIMEOUT)
        return result

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            verify=True,
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"Accept-Encoding": "identity", "User-Agent": "spa-ingest/1"},
        )

    async def _resource(self, client: httpx.AsyncClient, period: date) -> tuple[str, str]:
        got = await self._get(client, CATALOGUE_URL, _catalogue_allowed, MAX_CATALOGUE_BYTES)
        body, response = got.body, got.response
        if response.status_code != 200:
            raise IngestFailedError(Reason.UNEXPECTED_STATUS, status=response.status_code)
        try:
            document = json.loads(body)
        except (ValueError, RecursionError):
            raise IngestFailedError(Reason.CATALOGUE_INVALID) from None
        if not isinstance(document, dict) or document.get("success") is not True:
            raise IngestFailedError(Reason.CATALOGUE_INVALID)
        result = document.get("result")
        if not isinstance(result, dict):
            raise IngestFailedError(Reason.CATALOGUE_INVALID)
        if result.get("id") != DATASET or result.get("name") != DATASET:
            raise IngestFailedError(Reason.CATALOGUE_INVALID)
        organization = result.get("organization")
        if not isinstance(organization, dict) or organization.get("title") != PUBLISHER:
            raise IngestFailedError(Reason.PUBLISHER_CHANGED)
        if result.get("license_title") != LICENCE_TITLE:
            raise IngestFailedError(Reason.LICENCE_CHANGED)
        resources = result.get("resources")
        if not isinstance(resources, list):
            raise IngestFailedError(Reason.CATALOGUE_INVALID)
        wanted = period_name(period)
        matches = [r for r in resources if _is_csv(r) and r.get("name") == wanted]
        if not matches:
            raise IngestFailedError(Reason.RESOURCE_NOT_FOUND)
        if len(matches) > 1:
            raise IngestFailedError(Reason.RESOURCE_AMBIGUOUS)
        url, resource_id = matches[0]["url"], matches[0].get("id")
        listed = download_resource(url)
        if listed is None or not isinstance(resource_id, str) or listed != resource_id:
            raise IngestFailedError(Reason.URL_REFUSED)
        return wanted, url

    async def _download(
        self,
        client: httpx.AsyncClient,
        name: str,
        url: str,
        etag: str | None,
        conditional: Observation | None,
    ) -> Download | NotModified:
        headers = {"If-None-Match": etag} if etag else {}
        got = await self._get(client, url, _download_allowed, MAX_BODY_BYTES, headers)
        response = got.response
        if response.status_code == 304:
            # Only an answer to a request that carried the validator, at its own URL.
            # URL equality alone isn't enough: A -> B -> A ends at A without the header.
            if (
                etag is None
                or conditional is None
                or got.validator != etag
                or got.effective_url != url
            ):
                raise IngestFailedError(Reason.UNEXPECTED_STATUS, got.effective_url, 304)
            returned = response.headers.get("ETag")
            if returned is not None and strong_etag(returned) != etag:
                raise IngestFailedError(Reason.VALIDATOR_MISMATCH, got.effective_url, 304)
            return NotModified(got.effective_url, etag, conditional.manifest_id)
        return Download(
            resource_name=name,
            url=url,
            effective_url=got.effective_url,
            body=got.body,
            sha256=hashlib.sha256(got.body).hexdigest(),
            etag=_entity_tag(response),
            last_modified=_bounded_header(response, "Last-Modified", _MAX_LAST_MODIFIED),
            fetched_at=datetime.now(UTC),
        )

    async def _get(
        self,
        client: httpx.AsyncClient,
        url: str,
        allowed: Callable[[str], bool],
        limit: int,
        headers: dict[str, str] | None = None,
    ) -> _Got:
        """GET with manual redirects, retries, pacing and a byte limit.

        ``headers`` go to ``url`` itself only: a redirect target is requested without
        them, even when the redirect leads back to ``url``. Returns the complete body
        (empty for a 304), the final response, the URL that gave it and the
        ``If-None-Match`` the final request carried.
        """
        attempts = 0
        redirects = 0
        target = url
        sent = dict(headers or {})
        while True:
            if not allowed(target):
                raise IngestFailedError(Reason.URL_REFUSED)
            await self._pace()
            attempts += 1
            try:
                outcome = await self._once(client, target, limit, sent)
            except httpx.TransportError:
                if attempts >= MAX_ATTEMPTS:
                    raise IngestFailedError(Reason.UNAVAILABLE, url) from None
                await self._sleep(2.0**attempts)
                continue
            response, body = outcome
            status = response.status_code
            if status in _REDIRECTS:
                redirects += 1
                location = response.headers.get("Location")
                if redirects > MAX_REDIRECTS:
                    raise IngestFailedError(Reason.TOO_MANY_REDIRECTS, url, status)
                if not location:
                    raise IngestFailedError(Reason.UNEXPECTED_STATUS, url, status)
                if not _plain(location):
                    raise IngestFailedError(Reason.URL_REFUSED, url, status)
                try:
                    target = urljoin(target, location)
                except ValueError:
                    raise IngestFailedError(Reason.URL_REFUSED, url, status) from None
                sent = {}  # a validator belongs to its own URL's representation
                continue
            if status in _RETRY_STATUSES:
                if attempts >= MAX_ATTEMPTS:
                    raise IngestFailedError(Reason.UNAVAILABLE, url, status)
                delay = _retry_after(response.headers.get("Retry-After"), datetime.now(UTC))
                await self._sleep(max(delay, 2.0**attempts))
                continue
            return _Got(body, response, target, sent.get("If-None-Match"))

    async def _once(
        self, client: httpx.AsyncClient, url: str, limit: int, headers: dict[str, str]
    ) -> tuple[httpx.Response, bytes]:
        client.cookies.clear()  # nothing carried between requests
        async with client.stream("GET", url, headers=headers) as response:
            status = response.status_code
            if status in _REDIRECTS or status in _RETRY_STATUSES or status == 304:
                return response, b""
            if status == 206:
                raise IngestFailedError(Reason.PARTIAL_CONTENT, url, status)
            if status != 200:
                raise IngestFailedError(Reason.UNEXPECTED_STATUS, url, status)
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding != "identity":
                raise IngestFailedError(Reason.CONTENT_ENCODING, url, status)
            expected = _content_length(response, url)
            if expected is not None and expected > limit:
                raise IngestFailedError(Reason.LIMIT_EXCEEDED, url, status)
            body = bytearray()
            # Identity only (checked above), so these are exactly the bytes sent.
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > limit:
                    raise IngestFailedError(Reason.LIMIT_EXCEEDED, url, status)
                body += chunk
            if expected is not None and len(body) != expected:
                raise IngestFailedError(Reason.LENGTH_MISMATCH, url, status)
            if not body:
                raise IngestFailedError(Reason.LENGTH_MISMATCH, url, status)
            return response, bytes(body)

    async def _pace(self) -> None:
        now = self._clock()
        if self._last_request is not None:
            wait = self._last_request + MIN_INTERVAL_SECONDS - now
            if wait > 0:
                await self._sleep(wait)
        self._last_request = self._clock()


def _content_length(response: httpx.Response, url: str) -> int | None:
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    if not _DIGITS.fullmatch(value):
        raise IngestFailedError(Reason.LENGTH_MISMATCH, url, response.status_code)
    return int(value)


def _is_csv(resource: Any) -> bool:
    if not isinstance(resource, dict):
        return False
    url = resource.get("url")
    if not isinstance(url, str) or not _plain(url):
        return False
    try:
        return urlsplit(url).path.lower().endswith(".csv")
    except ValueError:
        return False
