"""Supplier identity for screening (SPA-15): search, verify, link, unlink and pending.

On demand only. ``search`` records Companies House candidates and their scores as
evidence, and links on its own only when exactly one active company's current name
equals the supplier's exactly after normalisation (method ``AUTO_EXACT_CURRENT``,
after its profile is read). Every other link is an operator's explicit confirmation
against the returned profile (``OPERATOR_CONFIRMED``). ``unlink`` reverses either kind
with a new version. Nothing is retried: a missing key, a 429, a 5xx or a timeout is
recorded as that check's outcome and leaves identity ``NOT_SCREENED``, and so does a
failed re-check of the linked company. A search that didn't read every result is
recorded as incomplete; it still auto-links one exact active name, and without a link
the supplier is pending as ``CH_INCOMPLETE``.

Identity applies only to suppliers with a company legal form; for any other supplier
it is ``NOT_APPLICABLE``, nothing is requested or recorded, and there is no pending
entry, linked or not.
"""

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from spa.domain.screening import (
    Assessment,
    Candidate,
    Listed,
    applies,
    assess,
    canonical_number,
    exact_current,
    normalise,
)


class Reason(StrEnum):
    """Why a check is ``NOT_SCREENED``: the shared screening reasons."""

    NO_KEY = "NO_KEY"
    COMPANY_UNVERIFIED = "COMPANY_UNVERIFIED"
    COMPANY_AMBIGUOUS = "COMPANY_AMBIGUOUS"
    CH_UNAVAILABLE = "CH_UNAVAILABLE"
    CH_RATE_LIMITED = "CH_RATE_LIMITED"
    CH_INCOMPLETE = "CH_INCOMPLETE"
    NO_ACTIVE_LIST = "NO_ACTIVE_LIST"
    LIST_INVALID = "LIST_INVALID"
    RELATED_NOT_RUN = "RELATED_NOT_RUN"
    # Re-run list only, never stored: no result against the active list yet.
    DIRECT_NOT_RUN = "DIRECT_NOT_RUN"


LOOKUP_FAILURES = (
    Reason.NO_KEY, Reason.CH_UNAVAILABLE, Reason.CH_RATE_LIMITED, Reason.CH_INCOMPLETE,
)  # fmt: skip
"""The reasons a Companies House call can fail with (``CH_INCOMPLETE``: the local
per-supplier cap stopped it)."""


class CheckState(StrEnum):
    """One check's state for one supplier."""

    COMPLETE = "COMPLETE"
    NOT_SCREENED = "NOT_SCREENED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class Kind(StrEnum):
    """What a recorded company check asked."""

    SEARCH = "SEARCH"
    PROFILE = "PROFILE"


class Outcome(StrEnum):
    """How a recorded company check ended."""

    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS = "AMBIGUOUS"
    NO_KEY = "NO_KEY"
    CH_UNAVAILABLE = "CH_UNAVAILABLE"
    CH_RATE_LIMITED = "CH_RATE_LIMITED"
    CH_INCOMPLETE = "CH_INCOMPLETE"


class Method(StrEnum):
    """How a link was made."""

    AUTO_EXACT_CURRENT = "AUTO_EXACT_CURRENT"
    OPERATOR_CONFIRMED = "OPERATOR_CONFIRMED"


METHOD_LABEL = {
    Method.AUTO_EXACT_CURRENT: "auto-linked (exact current name)",
    Method.OPERATOR_CONFIRMED: "operator-confirmed",
}


class LookupFailedError(Exception):
    """A Companies House call didn't answer usably; never retried."""

    def __init__(self, reason: Reason) -> None:
        """Keep the reason.

        Args:
            reason (Reason): One of ``LOOKUP_FAILURES``.
        """
        super().__init__(reason.value)
        self.reason = reason


class ProfileNotFoundError(Exception):
    """Companies House has no company with that number."""


class SupplierNotFoundError(Exception):
    """No such supplier in this tenant."""


class NotApplicableError(Exception):
    """The supplier has no company legal form: identity isn't checked, nothing is sent."""


class ConcurrentLinkError(Exception):
    """Another link or unlink for this supplier committed first; nothing was written."""


@dataclass(frozen=True, slots=True)
class Search:
    """One search's results, every page read.

    Attributes:
        listed (tuple[Listed, ...]): Every company returned.
        incomplete (bool): Not every result was read: the page limit, a short, missing or
            unusable page, or no total.
        digest (str): SHA-256 over the pages' response digests, in order.
    """

    listed: tuple[Listed, ...]
    incomplete: bool
    digest: str


@dataclass(frozen=True, slots=True)
class Profile:
    """A company profile.

    Attributes:
        number (str): Company number.
        name (str): Current registered name.
        status (str): Current status, as published.
        incorporated_on (date | None): Date of creation.
        dissolved_on (date | None): Date of cessation.
        postcode (str | None): Registered office postcode.
        previous_names (tuple[str, ...]): Earlier registered names.
        digest (str): SHA-256 of the response body.
    """

    number: str
    name: str
    status: str
    incorporated_on: date | None
    dissolved_on: date | None
    postcode: str | None
    previous_names: tuple[str, ...]
    digest: str


class CompanyRegistry(Protocol):
    """Companies House, through the adapter's shared request limits."""

    async def search(self, query: str, supplier: UUID) -> Search:
        """Search companies by name, up to the page limit.

        Raises:
            LookupFailedError: No key, unavailable or rate-limited.
        """
        ...

    async def profile(self, number: str, supplier: UUID) -> Profile:
        """Read one company's profile.

        Raises:
            ProfileNotFoundError: No such company.
            LookupFailedError: No key, unavailable or rate-limited.
        """
        ...


@dataclass(frozen=True, slots=True)
class Supplier:
    """A tenant's supplier and its published spellings.

    Attributes:
        id (UUID): The supplier.
        aliases (tuple[str, ...]): Its exact published spellings.
    """

    id: UUID
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CheckRecord:
    """A company check to record.

    Attributes:
        kind (Kind): Search or profile.
        outcome (Outcome): How it ended.
        query (str | None): The spellings searched, joined by `` | `` (search only).
        profile (Profile | None): The profile read (found profiles only).
        candidates (tuple[Candidate, ...]): Qualifying candidates (search only).
        incomplete (bool): The search didn't read every result.
        digest (str | None): SHA-256 of what was read; None when nothing answered.
    """

    kind: Kind
    outcome: Outcome
    query: str | None = None
    profile: Profile | None = None
    candidates: tuple[Candidate, ...] = ()
    incomplete: bool = False
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class Link:
    """A supplier's link state at one version.

    Attributes:
        version (int): The link version (1 is the first link).
        linked (bool): False for an unlink.
        number (str | None): The linked company number.
        method (Method | None): How it was linked.
        profile_check_id (UUID | None): The profile check it rests on.
    """

    version: int
    linked: bool
    number: str | None = None
    method: Method | None = None
    profile_check_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class LatestChecks:
    """A supplier's most recent checks, for its identity state.

    Attributes:
        last (Outcome | None): The latest check of any kind.
        last_search (Outcome | None): The latest search.
        search_incomplete (bool): The latest search didn't read every result.
        profiles (dict[str, tuple[UUID, Outcome]]): The latest profile check per
            requested company number: its id and outcome.
    """

    last: Outcome | None = None
    last_search: Outcome | None = None
    search_incomplete: bool = False
    profiles: dict[str, tuple[UUID, Outcome]] = field(default_factory=dict)


class CompanyStore(Protocol):
    """The worker's company-evidence transactions."""

    async def supplier(self, tenant_id: UUID, supplier_id: UUID) -> Supplier | None:
        """Read one supplier and its spellings; None if not in this tenant."""
        ...

    async def suppliers(self, tenant_id: UUID) -> list[Supplier]:
        """Read every supplier of the tenant with its spellings, by id."""
        ...

    async def record(self, tenant_id: UUID, supplier_id: UUID, check: CheckRecord) -> UUID:
        """Record one check; return its id."""
        ...

    async def link(self, tenant_id: UUID, supplier_id: UUID) -> Link | None:
        """Return the supplier's current link version, or None if never linked."""
        ...

    async def links(self, tenant_id: UUID) -> dict[UUID, Link]:
        """Return every supplier's current link version."""
        ...

    async def latest(self, tenant_id: UUID) -> dict[UUID, LatestChecks]:
        """Return every checked supplier's latest check outcomes."""
        ...

    async def profile(self, tenant_id: UUID, check_id: UUID) -> Profile | None:
        """Return the facts of one found profile check, or None."""
        ...

    async def write_link(self, tenant_id: UUID, supplier_id: UUID, link: Link) -> None:
        """Insert one link version.

        Raises:
            ConcurrentLinkError: The version already exists.
        """
        ...


@dataclass(frozen=True, slots=True)
class Identity:
    """A supplier's identity check.

    Attributes:
        state (CheckState): Complete, not screened or not applicable.
        reason (Reason | None): Why not screened.
        link (Link | None): The current link, if linked.
    """

    state: CheckState
    reason: Reason | None = None
    link: Link | None = None


def identity(supplier: Supplier, link: Link | None, latest: LatestChecks | None) -> Identity:
    """Return a supplier's identity state.

    Not applicable without a company legal form, whether linked or not. When linked,
    complete unless the latest read of the linked number since the link failed or found
    nothing (a re-check of another number never displaces the link). Otherwise not
    screened: for the latest failure, an ambiguous or incomplete last search, or no
    confirmed company.

    Args:
        supplier (Supplier): The supplier.
        link (Link | None): Its current link version.
        latest (LatestChecks | None): Its latest checks.

    Returns:
        Identity: The state, its reason and the current link.
    """
    current = link if link is not None and link.linked else None
    if not applies(supplier.aliases):
        return Identity(CheckState.NOT_APPLICABLE, None, current)
    checks = latest or LatestChecks()
    if current is not None:
        recheck = checks.profiles.get(current.number or "")
        if recheck is not None and recheck[0] != current.profile_check_id:
            if recheck[1].value in {r.value for r in LOOKUP_FAILURES}:
                return Identity(CheckState.NOT_SCREENED, Reason(recheck[1].value), current)
            if recheck[1] is Outcome.NOT_FOUND:
                return Identity(CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED, current)
        return Identity(CheckState.COMPLETE, None, current)
    if checks.last is not None and checks.last.value in {r.value for r in LOOKUP_FAILURES}:
        return Identity(CheckState.NOT_SCREENED, Reason(checks.last.value))
    if checks.last_search is Outcome.AMBIGUOUS:
        return Identity(CheckState.NOT_SCREENED, Reason.COMPANY_AMBIGUOUS)
    if checks.last_search is not None and checks.search_incomplete:
        return Identity(CheckState.NOT_SCREENED, Reason.CH_INCOMPLETE)
    return Identity(CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED)


def _facts(profile: Profile) -> tuple[object, ...]:
    # What a link shows; the body digest may change with fields nothing reads.
    return (
        profile.number, profile.name, profile.status, profile.incorporated_on,
        profile.dissolved_on, profile.postcode, profile.previous_names,
    )  # fmt: skip


@dataclass(frozen=True, slots=True)
class SearchResult:
    """What ``search`` did for one supplier.

    Attributes:
        supplier_id (UUID): The supplier.
        outcome (Outcome): The search's recorded outcome.
        candidates (tuple[Candidate, ...]): Qualifying candidates, best first.
        incomplete (bool): The search didn't read every result.
        linked (Link | None): A link this call made.
        identity (Identity): The supplier's identity afterwards.
        throttled (bool): Companies House answered 429; nothing more will be sent.
    """

    supplier_id: UUID
    outcome: Outcome
    candidates: tuple[Candidate, ...]
    incomplete: bool
    linked: Link | None
    identity: Identity
    throttled: bool = False


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """What ``verify`` did.

    Attributes:
        outcome (Outcome): The profile check's outcome.
        profile (Profile | None): The profile, when found.
        linked (Link | None): The link written on confirmation.
        identity (Identity): The supplier's identity afterwards.
    """

    outcome: Outcome
    profile: Profile | None
    linked: Link | None
    identity: Identity


@dataclass(frozen=True, slots=True)
class Pending:
    """One supplier on the re-run list.

    Attributes:
        supplier_id (UUID): The supplier.
        reason (Reason): Why one of its checks is not screened.
    """

    supplier_id: UUID
    reason: Reason


@dataclass(slots=True)
class Counts:
    """A tenant's identity outcomes, for evidence.

    Attributes:
        suppliers (int): Every supplier.
        not_applicable (int): Without a company legal form.
        linked (dict[str, int]): Applicable and linked, by method.
        not_screened (dict[str, int]): Applicable and not screened, by reason.
    """

    suppliers: int = 0
    not_applicable: int = 0
    linked: dict[str, int] = field(default_factory=dict)
    not_screened: dict[str, int] = field(default_factory=dict)


Confirm = Callable[[Profile], Awaitable[bool]]


def _searches(aliases: Sequence[str]) -> list[str]:
    # One search per distinct normalised spelling, using its first published form.
    seen: dict[str, str] = {}
    for alias in sorted(aliases):
        seen.setdefault(normalise(alias), alias)
    return [seen[k] for k in sorted(seen) if k]


def _combined(digests: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(digests).encode("ascii")).hexdigest()


class CompanyResolver:
    """The on-demand identity use cases, as the worker."""

    def __init__(self, store: CompanyStore, registry: CompanyRegistry) -> None:
        """Wire the ports.

        Args:
            store (CompanyStore): The worker's database identity.
            registry (CompanyRegistry): Companies House, rate-limited.
        """
        self._store = store
        self._registry = registry

    async def _supplier(self, tenant_id: UUID, supplier_id: UUID) -> Supplier:
        found = await self._store.supplier(tenant_id, supplier_id)
        if found is None:
            raise SupplierNotFoundError
        return found

    async def supplier(self, tenant_id: UUID, supplier_id: UUID) -> Supplier:
        """Return one supplier and its published spellings, for the operator to compare.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            Supplier: The supplier.

        Raises:
            SupplierNotFoundError: Not in this tenant.
        """
        return await self._supplier(tenant_id, supplier_id)

    async def identity(self, tenant_id: UUID, supplier_id: UUID) -> Identity:
        """Return one supplier's identity state.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            Identity: Its state.

        Raises:
            SupplierNotFoundError: Not in this tenant.
        """
        supplier = await self._supplier(tenant_id, supplier_id)
        link = await self._store.link(tenant_id, supplier_id)
        latest = (await self._store.latest(tenant_id)).get(supplier_id)
        return identity(supplier, link, latest)

    async def search(self, tenant_id: UUID, supplier_id: UUID) -> SearchResult:
        """Search Companies House for one supplier and record the evidence.

        Links only for one active exact current name, after reading its profile.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            SearchResult: The recorded outcome, candidates and any link.

        Raises:
            SupplierNotFoundError: Not in this tenant.
            NotApplicableError: No company legal form: nothing requested or recorded.
            ConcurrentLinkError: Another link committed first.
        """
        supplier = await self._applicable(tenant_id, supplier_id)
        queries = _searches(supplier.aliases)
        listed: list[Listed] = []
        digests: list[str] = []
        incomplete = False
        try:
            for query in queries:
                found = await self._registry.search(query, supplier_id)
                listed.extend(found.listed)
                digests.append(found.digest)
                incomplete = incomplete or found.incomplete
        except LookupFailedError as exc:
            await self._store.record(
                tenant_id, supplier_id,
                CheckRecord(Kind.SEARCH, Outcome(exc.reason.value), " | ".join(queries)),
            )  # fmt: skip
            outcome = Outcome(exc.reason.value)
            return await self._searched(
                tenant_id, supplier, outcome, throttled=outcome is Outcome.CH_RATE_LIMITED
            )
        assessment = assess(supplier.aliases, listed)
        outcome = (
            Outcome.AMBIGUOUS
            if assessment.ambiguous
            else Outcome.FOUND
            if assessment.candidates
            else Outcome.NOT_FOUND
        )
        record = CheckRecord(
            Kind.SEARCH, outcome, " | ".join(queries), None, assessment.candidates, incomplete,
            _combined(digests),
        )  # fmt: skip
        await self._store.record(tenant_id, supplier_id, record)
        linked, profiled = await self._auto_link(tenant_id, supplier, assessment)
        return await self._searched(
            tenant_id, supplier, outcome, assessment, incomplete, linked,
            throttled=profiled is Outcome.CH_RATE_LIMITED,
        )  # fmt: skip

    async def _applicable(self, tenant_id: UUID, supplier_id: UUID) -> Supplier:
        supplier = await self._supplier(tenant_id, supplier_id)
        if not applies(supplier.aliases):
            raise NotApplicableError
        return supplier

    async def _auto_link(
        self, tenant_id: UUID, supplier: Supplier, assessment: Assessment
    ) -> tuple[Link | None, Outcome | None]:
        if assessment.auto_link is None:
            return None, None
        # Only a never-linked supplier: after any link or unlink, a person decides.
        if await self._store.link(tenant_id, supplier.id) is not None:
            return None, None
        number = canonical_number(assessment.auto_link.number)
        if number is None:
            return None, None
        profile_id, profile, outcome = await self._read_profile(tenant_id, supplier.id, number)
        if profile is None or not exact_current(supplier.aliases, profile.name, profile.status):
            return None, outcome
        link = Link(1, True, profile.number, Method.AUTO_EXACT_CURRENT, profile_id)
        await self._store.write_link(tenant_id, supplier.id, link)
        return link, outcome

    async def _read_profile(
        self, tenant_id: UUID, supplier_id: UUID, number: str
    ) -> tuple[UUID, Profile | None, Outcome]:
        profile: Profile | None = None
        try:
            profile = await self._registry.profile(number, supplier_id)
            if profile.number != number:
                # A profile for another number says nothing about this one.
                profile = None
                raise LookupFailedError(Reason.CH_UNAVAILABLE)
            digest = profile.digest
            record = CheckRecord(Kind.PROFILE, Outcome.FOUND, number, profile, digest=digest)
        except ProfileNotFoundError:
            record = CheckRecord(Kind.PROFILE, Outcome.NOT_FOUND, number)
        except LookupFailedError as exc:
            record = CheckRecord(Kind.PROFILE, Outcome(exc.reason.value), number)
        return await self._store.record(tenant_id, supplier_id, record), profile, record.outcome

    async def _searched(
        self,
        tenant_id: UUID,
        supplier: Supplier,
        outcome: Outcome,
        assessment: Assessment | None = None,
        incomplete: bool = False,
        linked: Link | None = None,
        *,
        throttled: bool = False,
    ) -> SearchResult:
        link = await self._store.link(tenant_id, supplier.id)
        latest = (await self._store.latest(tenant_id)).get(supplier.id)
        return SearchResult(
            supplier.id, outcome, assessment.candidates if assessment else (), incomplete, linked,
            identity(supplier, link, latest), throttled,
        )  # fmt: skip

    async def verify(
        self, tenant_id: UUID, supplier_id: UUID, number: str, confirm: Confirm
    ) -> VerifyResult:
        """Read a company's profile and link it only on the operator's confirmation.

        Confirming the linked number again writes a new version only when the profile's
        facts changed, so the dated view follows the newest confirmed profile.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            number (str): The company number to verify.
            confirm (Confirm): Shown the profile; True links this supplier to it.

        Returns:
            VerifyResult: The profile check and any link written.

        Raises:
            SupplierNotFoundError: Not in this tenant.
            NotApplicableError: No company legal form: nothing requested or recorded.
            ConcurrentLinkError: Another link committed first.
        """
        supplier = await self._applicable(tenant_id, supplier_id)
        requested = canonical_number(number) or number
        profile_id, profile, outcome = await self._read_profile(tenant_id, supplier_id, requested)
        linked: Link | None = None
        if profile is not None and await confirm(profile):
            current = await self._store.link(tenant_id, supplier_id)
            held = (
                await self._store.profile(tenant_id, current.profile_check_id)
                if current is not None and current.linked and current.profile_check_id
                else None
            )
            if (
                current is not None
                and current.linked
                and current.number == profile.number
                and (held is not None and _facts(held) == _facts(profile))
            ):
                linked = None  # the same company with the same facts: no new version
            else:
                linked = Link(
                    (current.version if current else 0) + 1, True, profile.number,
                    Method.OPERATOR_CONFIRMED, profile_id,
                )  # fmt: skip
                await self._store.write_link(tenant_id, supplier_id, linked)
        link = await self._store.link(tenant_id, supplier_id)
        latest = (await self._store.latest(tenant_id)).get(supplier_id)
        return VerifyResult(outcome, profile, linked, identity(supplier, link, latest))

    async def unlink(self, tenant_id: UUID, supplier_id: UUID) -> Link | None:
        """Reverse the current link, of either kind, with a new version.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.

        Returns:
            Link | None: The unlink written; None when not linked.

        Raises:
            SupplierNotFoundError: Not in this tenant.
            ConcurrentLinkError: Another link committed first.
        """
        await self._supplier(tenant_id, supplier_id)
        current = await self._store.link(tenant_id, supplier_id)
        if current is None or not current.linked:
            return None
        unlink = Link(current.version + 1, False)
        await self._store.write_link(tenant_id, supplier_id, unlink)
        return unlink

    async def states(self, tenant_id: UUID) -> list[tuple[Supplier, Identity]]:
        """Return every supplier's identity state, by supplier id.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            list[tuple[Supplier, Identity]]: Each supplier and its state.
        """
        suppliers = await self._store.suppliers(tenant_id)
        links = await self._store.links(tenant_id)
        latest = await self._store.latest(tenant_id)
        return [(s, identity(s, links.get(s.id), latest.get(s.id))) for s in suppliers]

    async def pending(self, tenant_id: UUID) -> list[Pending]:
        """Return the re-run list: every applicable identity check not screened.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            list[Pending]: Suppliers and reasons, by supplier id.
        """
        return [
            Pending(s.id, i.reason)
            for s, i in await self.states(tenant_id)
            if i.state is CheckState.NOT_SCREENED and i.reason is not None
        ]

    async def counts(self, tenant_id: UUID) -> Counts:
        """Count the tenant's identity outcomes.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            Counts: By state, method and reason.
        """
        counts = Counts()
        for _, state in await self.states(tenant_id):
            counts.suppliers += 1
            if state.state is CheckState.NOT_APPLICABLE:
                counts.not_applicable += 1
            elif state.state is CheckState.COMPLETE and state.link and state.link.method:
                key = state.link.method.value
                counts.linked[key] = counts.linked.get(key, 0) + 1
            elif state.reason is not None:
                key = state.reason.value
                counts.not_screened[key] = counts.not_screened.get(key, 0) + 1
        return counts
