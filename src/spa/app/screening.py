"""Supplier identity for screening (SPA-15): search, verify, link, unlink and pending.

On demand only. ``search`` records Companies House candidates and their scores as
evidence, and links on its own only when exactly one active company's current name
equals the supplier's exactly after normalisation (method ``AUTO_EXACT_CURRENT``,
after its profile is read). Every other link is an operator's explicit confirmation
against the returned profile (``OPERATOR_CONFIRMED``). ``unlink`` reverses either kind
with a new version. Nothing is retried: a missing key, a 429, a 5xx or a timeout is
recorded as that check's outcome and leaves identity ``NOT_SCREENED``.

Identity applies only to suppliers with a company legal form; for any other supplier
it is ``NOT_APPLICABLE`` with no pending entry, linked or not.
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


LOOKUP_FAILURES = (Reason.NO_KEY, Reason.CH_UNAVAILABLE, Reason.CH_RATE_LIMITED)
"""The reasons a Companies House call can fail with."""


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
            reason (Reason): ``NO_KEY``, ``CH_UNAVAILABLE`` or ``CH_RATE_LIMITED``.
        """
        super().__init__(reason.value)
        self.reason = reason


class ProfileNotFoundError(Exception):
    """Companies House has no company with that number."""


class SupplierNotFoundError(Exception):
    """No such supplier in this tenant."""


class ConcurrentLinkError(Exception):
    """Another link or unlink for this supplier committed first; nothing was written."""


@dataclass(frozen=True, slots=True)
class Search:
    """One search's results, every page read.

    Attributes:
        listed (tuple[Listed, ...]): Every company returned.
        capped (bool): More results remained past the page limit.
        digest (str): SHA-256 over the pages' response digests, in order.
    """

    listed: tuple[Listed, ...]
    capped: bool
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
        capped (bool): The search stopped at its page limit.
        digest (str | None): SHA-256 of what was read; None when nothing answered.
    """

    kind: Kind
    outcome: Outcome
    query: str | None = None
    profile: Profile | None = None
    candidates: tuple[Candidate, ...] = ()
    capped: bool = False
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
    """

    last: Outcome | None = None
    last_search: Outcome | None = None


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

    Not applicable without a company legal form, whether linked or not; complete when
    linked; otherwise not screened, for the latest failure, an ambiguous last search,
    or no confirmed company.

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
    if current is not None:
        return Identity(CheckState.COMPLETE, None, current)
    checks = latest or LatestChecks()
    if checks.last is not None and checks.last.value in {r.value for r in LOOKUP_FAILURES}:
        return Identity(CheckState.NOT_SCREENED, Reason(checks.last.value))
    if checks.last_search is Outcome.AMBIGUOUS:
        return Identity(CheckState.NOT_SCREENED, Reason.COMPANY_AMBIGUOUS)
    return Identity(CheckState.NOT_SCREENED, Reason.COMPANY_UNVERIFIED)


@dataclass(frozen=True, slots=True)
class SearchResult:
    """What ``search`` did for one supplier.

    Attributes:
        supplier_id (UUID): The supplier.
        outcome (Outcome): The search's recorded outcome.
        candidates (tuple[Candidate, ...]): Qualifying candidates, best first.
        capped (bool): The search hit its page limit.
        linked (Link | None): A link this call made.
        identity (Identity): The supplier's identity afterwards.
    """

    supplier_id: UUID
    outcome: Outcome
    candidates: tuple[Candidate, ...]
    capped: bool
    linked: Link | None
    identity: Identity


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
        reason (Reason): Why its identity check is not screened.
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
            ConcurrentLinkError: Another link committed first.
        """
        supplier = await self._supplier(tenant_id, supplier_id)
        queries = _searches(supplier.aliases)
        listed: list[Listed] = []
        digests: list[str] = []
        capped = False
        try:
            for query in queries:
                found = await self._registry.search(query, supplier_id)
                listed.extend(found.listed)
                digests.append(found.digest)
                capped = capped or found.capped
        except LookupFailedError as exc:
            await self._store.record(
                tenant_id, supplier_id,
                CheckRecord(Kind.SEARCH, Outcome(exc.reason.value), " | ".join(queries)),
            )  # fmt: skip
            return await self._searched(tenant_id, supplier, Outcome(exc.reason.value))
        assessment = assess(supplier.aliases, listed, capped)
        outcome = (
            Outcome.AMBIGUOUS
            if assessment.ambiguous
            else Outcome.FOUND
            if assessment.candidates
            else Outcome.NOT_FOUND
        )
        record = CheckRecord(
            Kind.SEARCH, outcome, " | ".join(queries), None, assessment.candidates, capped,
            _combined(digests),
        )  # fmt: skip
        await self._store.record(tenant_id, supplier_id, record)
        linked = await self._auto_link(tenant_id, supplier, assessment)
        return await self._searched(tenant_id, supplier, outcome, assessment, capped, linked)

    async def _auto_link(
        self, tenant_id: UUID, supplier: Supplier, assessment: Assessment
    ) -> Link | None:
        if assessment.auto_link is None:
            return None
        # Only a never-linked supplier: after any link or unlink, a person decides.
        if await self._store.link(tenant_id, supplier.id) is not None:
            return None
        number = assessment.auto_link.number
        profile_id, profile, _ = await self._read_profile(tenant_id, supplier.id, number)
        if profile is None or not exact_current(supplier.aliases, profile.name, profile.status):
            return None
        link = Link(1, True, profile.number, Method.AUTO_EXACT_CURRENT, profile_id)
        await self._store.write_link(tenant_id, supplier.id, link)
        return link

    async def _read_profile(
        self, tenant_id: UUID, supplier_id: UUID, number: str
    ) -> tuple[UUID, Profile | None, Outcome]:
        profile: Profile | None = None
        try:
            profile = await self._registry.profile(number, supplier_id)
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
        capped: bool = False,
        linked: Link | None = None,
    ) -> SearchResult:
        link = await self._store.link(tenant_id, supplier.id)
        latest = (await self._store.latest(tenant_id)).get(supplier.id)
        return SearchResult(
            supplier.id, outcome, assessment.candidates if assessment else (), capped, linked,
            identity(supplier, link, latest),
        )  # fmt: skip

    async def verify(
        self, tenant_id: UUID, supplier_id: UUID, number: str, confirm: Confirm
    ) -> VerifyResult:
        """Read a company's profile and link it only on the operator's confirmation.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            number (str): The company number to verify.
            confirm (Confirm): Shown the profile; True links this supplier to it.

        Returns:
            VerifyResult: The profile check and any link written.

        Raises:
            SupplierNotFoundError: Not in this tenant.
            ConcurrentLinkError: Another link committed first.
        """
        supplier = await self._supplier(tenant_id, supplier_id)
        profile_id, profile, outcome = await self._read_profile(tenant_id, supplier_id, number)
        linked: Link | None = None
        if profile is not None and await confirm(profile):
            current = await self._store.link(tenant_id, supplier_id)
            if current is not None and current.linked and current.number == profile.number:
                linked = None  # already linked to this company: no new version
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
