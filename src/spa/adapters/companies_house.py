"""Companies House public data API: search, profile, officers and PSCs, under shared limits.

One thin client (httpx, HTTP Basic with the key as the user name). Every request first
takes a slot from one in-process budget shared with the related-party checks: at most
550 requests in any 300 seconds (the client waits for a slot) and 250 per supplier per
process (past it, that supplier's check stops as ``CH_INCOMPLETE``). Nothing is retried:
a 429 is ``CH_RATE_LIMITED`` and stops every later request in the process too; a 5xx, a
timeout, a transport error, a refused key, an unusable body or a profile for another
number is ``CH_UNAVAILABLE``. With no key configured, no request is made (``NO_KEY``).

A search is complete only when it read every result it was told of: a total was given,
that many rows arrived within the page limit, and every row was usable. Anything less
is marked incomplete, which never auto-links.

The related-party read takes a company's officers, PSCs and PSC statements, each up to
the same page limit, and keeps only active ones (no resignation or cessation). Each list
counts only when the register accounted for it: a total, pages at the offsets asked for
and no record twice. A 404 is an empty PSC or statement list, but never an empty officer
list. It is incomplete when any list wasn't read in full, a party has no name that can be
scored, an appointment can't be told apart from another, a PSC is super-secure or of a
kind not listed here, an active statement is anything but that there is no registrable
PSC or a restrictions notice, or there is neither a PSC nor a statement that there is
none. A failed read stops the company's reads and keeps what was read before it.

Each response body's SHA-256 is kept as evidence. An optional capture directory, for an
operator's local development session only, keeps each exchange for scrubbing before
anything is committed; the key is never written, logged or returned.
"""

import asyncio
import hashlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode
from uuid import UUID

import httpx

from spa.app.sanctions import RelatedParties, RelatedParty
from spa.app.screening import (
    LookupFailedError,
    Profile,
    ProfileNotFoundError,
    Reason,
    Search,
)
from spa.domain.screening import UNKNOWN, Listed, canonical_number, normalise

BASE_URL: Final = "https://api.company-information.service.gov.uk"
# The register's own spelling ("signficant") and the corrected one, in case it changes.
NO_PSC_STATEMENTS: Final = frozenset({
    "no-individual-or-entity-with-signficant-control",
    "no-individual-or-entity-with-significant-control",
    "no-individual-or-entity-with-signficant-control-partnership",
    "no-individual-or-entity-with-significant-control-partnership",
})  # fmt: skip
# Notices to an identified PSC: they say nothing about whether every PSC is known.
NOTICE_STATEMENTS: Final = frozenset(
    {"restrictions-notice-issued-to-psc", "restrictions-notice-issued-to-psc-partnership"}
)
PERSON_KINDS: Final = frozenset(
    {"individual-person-with-significant-control", "individual-beneficial-owner"}
)
CORPORATE_KINDS: Final = frozenset({
    "corporate-entity-person-with-significant-control",
    "legal-person-person-with-significant-control",
    "corporate-entity-beneficial-owner",
    "legal-person-beneficial-owner",
})  # fmt: skip


@dataclass(frozen=True, slots=True)
class Limits:
    """Request limits; each is a setting, changeable without a code change.

    Attributes:
        window_requests (int): Requests allowed in any window.
        window_seconds (float): The window's length.
        supplier_requests (int): Requests allowed per supplier per process.
        pages (int): Search pages read at most.
        page_size (int): Results per search page.
        timeout_seconds (float): Per request.
    """

    window_requests: int = 550
    window_seconds: float = 300.0
    supplier_requests: int = 250
    pages: int = 5
    page_size: int = 100
    timeout_seconds: float = 10.0


class RequestBudget:
    """The shared in-process limiter: a sliding window plus a per-supplier cap."""

    def __init__(
        self,
        limits: Limits,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Start empty.

        Args:
            limits (Limits): The limits.
            clock (Callable[[], float]): Monotonic seconds.
            sleep (Callable[[float], Awaitable[None]]): Waits for a slot.
        """
        self._limits = limits
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()
        self._per_supplier: dict[UUID, int] = {}
        self._lock = asyncio.Lock()
        self._halted = False

    @property
    def halted(self) -> bool:
        """Whether Companies House throttled this process (no request is sent after)."""
        return self._halted

    def halt(self) -> None:
        """Stop every later request: Companies House answered 429."""
        self._halted = True

    def used(self, supplier: UUID) -> int:
        """Return the requests a supplier has used.

        Args:
            supplier (UUID): The supplier.

        Returns:
            int: Requests taken so far.
        """
        return self._per_supplier.get(supplier, 0)

    async def take(self, supplier: UUID) -> None:
        """Take one request slot, waiting for the window if it's full.

        Args:
            supplier (UUID): The supplier the request is for.

        Raises:
            LookupFailedError: ``CH_RATE_LIMITED`` after a 429 in this process;
                ``CH_INCOMPLETE`` once the supplier's own cap is reached.
        """
        async with self._lock:
            if self._halted:
                raise LookupFailedError(Reason.CH_RATE_LIMITED)
            if self.used(supplier) >= self._limits.supplier_requests:
                raise LookupFailedError(Reason.CH_INCOMPLETE)
            while True:
                now = self._clock()
                while self._sent and now - self._sent[0] >= self._limits.window_seconds:
                    self._sent.popleft()
                if len(self._sent) < self._limits.window_requests:
                    break
                await self._sleep(self._limits.window_seconds - (now - self._sent[0]))
            self._sent.append(self._clock())
            self._per_supplier[supplier] = self.used(supplier) + 1


class Capture:
    """Keeps each exchange for an operator's local session: index plus bodies."""

    def __init__(self, directory: Path) -> None:
        """Write under ``directory`` (created if missing).

        Args:
            directory (Path): Outside the repository; scrub before committing anything.
                An existing capture there is appended to.
        """
        directory.mkdir(parents=True, exist_ok=True)
        self._dir = directory
        # Later runs into the same directory append, so one session is one capture.
        index = directory / "index.json"
        self._index: list[dict[str, object]] = (
            json.loads(index.read_text("utf-8")) if index.is_file() else []
        )

    def keep(self, request: str, status: int, body: bytes) -> None:
        """Keep one exchange.

        Args:
            request (str): Method, path and query, without credentials.
            status (int): The HTTP status.
            body (bytes): The response body.
        """
        name = f"{len(self._index) + 1:04d}.json"
        (self._dir / name).write_bytes(body)
        self._index.append({"request": request, "status": status, "body": name})
        (self._dir / "index.json").write_text(
            json.dumps(self._index, indent=2) + "\n", encoding="utf-8"
        )


def _date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _listed(item: object) -> Listed | None:
    if not isinstance(item, dict):
        return None
    number = canonical_number(_text(item.get("company_number")) or "")
    name = _text(item.get("title"))
    if number is None or name is None:
        return None
    return Listed(number, name, _text(item.get("company_status")) or UNKNOWN)


def _total(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _profile(body: dict[str, Any], digest: str, requested: str) -> Profile:
    number = canonical_number(_text(body.get("company_number")) or "")
    name = _text(body.get("company_name"))
    # A profile for any other number is no evidence about the one asked for.
    if number != requested or name is None:
        raise LookupFailedError(Reason.CH_UNAVAILABLE)
    office = body.get("registered_office_address")
    postcode = _text(office.get("postal_code")) if isinstance(office, dict) else None
    previous = body.get("previous_company_names")
    names = tuple(
        n for p in previous if isinstance(p, dict) and (n := _text(p.get("name")))
    ) if isinstance(previous, list) else ()  # fmt: skip
    return Profile(
        number, name, _text(body.get("company_status")) or UNKNOWN,
        _date(body.get("date_of_creation")), _date(body.get("date_of_cessation")),
        postcode, names, digest,
    )  # fmt: skip


def _birth_month(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    month, year = value.get("month"), value.get("year")
    if isinstance(month, int) and isinstance(year, int) and 1 <= month <= 12 and year > 0:
        return f"{year:04d}-{month:02d}"
    return None


def _register_id(link: object) -> str | None:
    # The last path segment that isn't "appointments": the register's own id.
    parts = (
        [p for p in link.split("/") if p and p != "appointments"] if isinstance(link, str) else []
    )
    return parts[-1] if parts else None


def _registration(item: dict[str, Any]) -> str | None:
    # Only the number: the lists give service and correspondence addresses, never the
    # registered office, so no postcode from them can corroborate.
    ident = item.get("identification")
    return _text(ident.get("registration_number")) if isinstance(ident, dict) else None


def _scorable(name: str | None) -> bool:
    return name is not None and bool(normalise(name))


def _named(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def _officer(number: str, item: dict[str, Any]) -> RelatedParty | None:
    name = _text(item.get("name"))
    if name is None or not _scorable(name):
        return None
    role = _text(item.get("officer_role")) or "officer"
    raw = item.get("links")
    links: dict[str, Any] = raw if isinstance(raw, dict) else {}
    # The appointment's own link; without it, the officer's and the role, then the name's.
    appointment = _register_id(links.get("self"))
    found = links.get("officer")
    person = _register_id(found.get("appointments")) if isinstance(found, dict) else None
    ref = appointment or f"{person or _named(name)}:{role}"
    key = f"{number}:officer:{ref}"
    when = _date(item.get("appointed_on"))
    if role.startswith("corporate"):
        return RelatedParty("OFFICER", key, (name,), role, False, (), when, None, None,
                            _registration(item))  # fmt: skip
    return RelatedParty(
        "OFFICER", key, (name,), role, True, (), when, _birth_month(item.get("date_of_birth")),
        _text(item.get("nationality")),
    )  # fmt: skip


def _psc(number: str, item: dict[str, Any]) -> RelatedParty | None:
    """One active PSC; None when it can't be screened (no name, super-secure, unknown)."""
    kind = _text(item.get("kind")) or ""
    name = _text(item.get("name"))
    person = kind in PERSON_KINDS
    if name is None or not _scorable(name) or not (person or kind in CORPORATE_KINDS):
        return None
    links = item.get("links")
    ref = _register_id(links.get("self")) if isinstance(links, dict) else None
    key = f"{number}:psc:{ref or f'{_named(name)}:{kind}'}"
    natures = item.get("natures_of_control")
    band = tuple(n for n in natures if isinstance(n, str)) if isinstance(natures, list) else ()
    when = _date(item.get("notified_on"))
    if not person:
        return RelatedParty("PSC", key, (name,), kind, False, band, when, None, None,
                            _registration(item))  # fmt: skip
    elements = item.get("name_elements")
    parts = (
        [_text(elements.get(k)) for k in ("forename", "middle_name", "surname")]
        if isinstance(elements, dict) else []
    )  # fmt: skip
    composed = " ".join(p for p in parts if p)
    forms = (name, composed) if composed and composed != name else (name,)
    return RelatedParty(
        "PSC", key, forms, kind, True, band, when, _birth_month(item.get("date_of_birth")),
        _text(item.get("nationality")),
    )  # fmt: skip


def _active(item: dict[str, Any]) -> bool:
    return not (item.get("resigned_on") or item.get("ceased_on") or item.get("ceased") is True)


class CompaniesHouse:
    """The registry port over Companies House's public data API."""

    def __init__(
        self,
        key: str | None,
        budget: RequestBudget,
        limits: Limits = Limits(),
        base_url: str = BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        capture: Capture | None = None,
    ) -> None:
        """Configure the client; with no key, every call is ``NO_KEY``.

        Args:
            key (str | None): The API key, or None when not configured.
            budget (RequestBudget): The shared limiter.
            limits (Limits): Pages, page size and timeout.
            base_url (str): The API origin.
            transport (httpx.AsyncBaseTransport | None): For offline replay in tests.
            capture (Capture | None): Keep exchanges for a local development session.
        """
        self._key = key
        self._budget = budget
        self._limits = limits
        self._base = base_url.rstrip("/")
        self._transport = transport
        self._capture = capture

    async def _get(self, path: str, params: dict[str, str], supplier: UUID) -> tuple[int, bytes]:
        if not self._key:
            raise LookupFailedError(Reason.NO_KEY)
        await self._budget.take(supplier)
        request = path + ("?" + urlencode(params) if params else "")
        try:
            async with httpx.AsyncClient(
                base_url=self._base,
                auth=httpx.BasicAuth(self._key, ""),
                timeout=self._limits.timeout_seconds,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = await client.get(path, params=params)
        except httpx.HTTPError:
            raise LookupFailedError(Reason.CH_UNAVAILABLE) from None
        if self._capture is not None:
            self._capture.keep(f"GET {request}", response.status_code, response.content)
        if response.status_code == 429:
            self._budget.halt()
            raise LookupFailedError(Reason.CH_RATE_LIMITED)
        if response.status_code not in (200, 404):
            raise LookupFailedError(Reason.CH_UNAVAILABLE)
        return response.status_code, response.content

    @staticmethod
    def _json(body: bytes) -> dict[str, Any]:
        try:
            value = json.loads(body)
        except ValueError:
            raise LookupFailedError(Reason.CH_UNAVAILABLE) from None
        if not isinstance(value, dict):
            raise LookupFailedError(Reason.CH_UNAVAILABLE)
        return value

    async def search(self, query: str, supplier: UUID) -> Search:
        """Search companies by name, up to the page limit.

        Args:
            query (str): The supplier spelling.
            supplier (UUID): The supplier, for its request cap.

        Returns:
            Search: Every listed company, whether incomplete, and the pages' digest.

        Raises:
            LookupFailedError: No key, rate-limited or unavailable.
        """
        listed: list[Listed] = []
        digests: list[str] = []
        numbers: set[str] = set()
        received, advertised, steady, unusable, missing = 0, None, True, False, False
        size = self._limits.page_size
        for page in range(self._limits.pages):
            params = {"q": query, "items_per_page": str(size), "start_index": str(page * size)}
            status, body = await self._get("/search/companies", params, supplier)
            digests.append(hashlib.sha256(body).hexdigest())
            if status == 404:
                missing = True
                break
            parsed = self._json(body)
            items = parsed.get("items")
            if not isinstance(items, list):
                raise LookupFailedError(Reason.CH_UNAVAILABLE)
            for item in items:
                found = _listed(item)
                unusable = unusable or found is None
                if found is not None:
                    listed.append(found)
                    numbers.add(found.number)
            received += len(items)
            total = _total(parsed.get("total_results"))
            if page == 0:
                advertised = total
            elif total != advertised:
                steady = False  # the result set moved between pages
                break
            # No total, a short page or every row read: no further page can help.
            if total is None or len(items) < size or received >= total:
                break
        # Complete means one steady total, met by that many distinct companies.
        complete = (
            advertised is not None and steady and len(numbers) == advertised
            and not unusable and not missing
        )  # fmt: skip
        combined = hashlib.sha256("\n".join(digests).encode("ascii")).hexdigest()
        return Search(tuple(listed), not complete, combined)

    async def _pages(self, path: str, supplier: UUID, items: list[object], optional: bool) -> bool:
        """Read one list up to the page limit into ``items``; whether every one was read.

        A 404 on the first page is an empty list only where the list is ``optional``. A
        page at another offset than asked, a record seen twice, a total that moves or
        is missing leaves it unread. A failed request raises with the earlier pages
        kept in ``items``.
        """
        advertised: int | None = None
        size = self._limits.page_size
        seen: set[str] = set()
        for page in range(self._limits.pages):
            offset = page * size
            params = {"items_per_page": str(size), "start_index": str(offset)}
            status, body = await self._get(path, params, supplier)
            if status == 404:
                return optional and page == 0
            parsed = self._json(body)
            rows = parsed.get("items", [])
            if not isinstance(rows, list):
                raise LookupFailedError(Reason.CH_UNAVAILABLE)
            repeated = False
            for row in rows:  # each row as it comes, so a repeat on the same page counts
                record = json.dumps(row, sort_keys=True)
                repeated = repeated or record in seen
                if record not in seen:
                    seen.add(record)
                    items.append(row)
            start = parsed.get("start_index")
            if repeated or (start is not None and start != offset):
                return False  # the register repeated itself, so something may be missing
            total = _total(parsed.get("total_results"))
            if page == 0:
                advertised = total
            elif total != advertised:
                return False  # the list moved between pages
            if total is None or len(rows) < size or len(items) >= total:
                break
        return advertised is not None and len(items) == advertised

    async def related(self, number: str, supplier: UUID) -> RelatedParties:
        """Read a company's active officers and PSCs, and its PSC statements, once.

        Args:
            number (str): The linked company's number.
            supplier (UUID): The supplier, for its request cap.

        Returns:
            RelatedParties: Every active officer and screenable PSC read, whether anything
            was left unread or can't be screened, and the reason a read failed. A failed
            read stops the company's reads; what came before it is kept.

        Raises:
            LookupFailedError: The number isn't a company number.
        """
        requested = canonical_number(number)
        if requested is None:
            raise LookupFailedError(Reason.CH_UNAVAILABLE)
        base = f"/company/{requested}"
        lists: tuple[list[object], list[object], list[object]] = ([], [], [])
        officers, pscs, statements = lists
        read: list[bool] = []
        failure: Reason | None = None
        paths = ("officers", "persons-with-significant-control",
                 "persons-with-significant-control-statements")  # fmt: skip
        try:
            for path, items in zip(paths, lists, strict=True):
                read.append(
                    await self._pages(f"{base}/{path}", supplier, items, path != "officers")
                )
        except LookupFailedError as exc:
            failure = exc.reason
        incomplete = failure is not None or not all(read)
        parties: dict[str, RelatedParty] = {}
        found: RelatedParty | None
        active_pscs = 0
        for kind, items in (("OFFICER", officers), ("PSC", pscs)):
            for item in items:
                if not isinstance(item, dict):
                    incomplete = True
                    continue
                if not _active(item):
                    continue
                active_pscs += kind == "PSC"
                found = _officer(requested, item) if kind == "OFFICER" else _psc(requested, item)
                if found is None or found.key in parties:
                    incomplete = True  # unscreenable, or two the register doesn't tell apart
                    continue
                parties[found.key] = found
        incomplete = incomplete or any(not isinstance(s, dict) for s in statements)
        said = {_text(s.get("statement")) for s in statements if isinstance(s, dict) and _active(s)}
        if said - NO_PSC_STATEMENTS - NOTICE_STATEMENTS:
            incomplete = True  # a PSC exists but isn't identified or confirmed, or unknown
        if failure is None and active_pscs == 0 and not said & NO_PSC_STATEMENTS:
            incomplete = True  # no PSC, and no statement that there is none
        return RelatedParties(tuple(parties.values()), incomplete, failure)

    async def profile(self, number: str, supplier: UUID) -> Profile:
        """Read one company's profile.

        Args:
            number (str): The company number.
            supplier (UUID): The supplier, for its request cap.

        Returns:
            Profile: The profile and its body's digest.

        Raises:
            ProfileNotFoundError: No such company.
            LookupFailedError: No key, rate-limited or unavailable.
        """
        requested = canonical_number(number)
        if requested is None:
            raise ProfileNotFoundError
        status, body = await self._get(f"/company/{requested}", {}, supplier)
        if status == 404:
            raise ProfileNotFoundError
        return _profile(self._json(body), hashlib.sha256(body).hexdigest(), requested)
