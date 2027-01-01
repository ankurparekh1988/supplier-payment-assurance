"""Load the UK Sanctions List and screen suppliers against it (SPA-17, SPA-18).

On demand only. ``ListLoader.load`` validates one file and records the attempt: a file
that validates becomes the active version, one that fails leaves no active list (so
screening stops on ``LIST_INVALID``, never on an older success), and an older file is
refused outright. ``Screener.screen`` scores every supplier spelling against the active
list, records each supplier's result and check states, and opens or extends a
restricted case for each hit. A run whose list was replaced while it scored is refused
with nothing written.

The related check applies, like identity, only to a supplier with a company legal form.
For a verified link it reads the company's active officers and PSCs once, one hop, and
screens each in memory: only hits are kept, never a non-matching person's details. An
unverified company, no list, or a failed or incomplete read leaves it not screened, with
its reason. A supplier is ``NO_MATCH`` only when every check that applies completed with
no hit.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from spa.app.screening import (
    CheckState,
    CompanyResolver,
    CompanyStore,
    Identity,
    LookupFailedError,
    Pending,
    Reason,
    Supplier,
    SupplierNotFoundError,
)
from spa.domain.sanctions import (
    Action,
    Entry,
    Hit,
    Index,
    Relationship,
    Result,
    Subject,
    case_key,
    overall,
)


class Invalid(StrEnum):
    """Why a list file failed."""

    NOT_XML = "NOT_XML"
    DOCTYPE = "DOCTYPE"
    SCHEMA = "SCHEMA"
    FIELDS = "FIELDS"


class Validation(StrEnum):
    """How a list file was validated."""

    PUBLISHED_SCHEMA = "PUBLISHED_SCHEMA"
    FIELDS_ONLY = "FIELDS_ONLY"


class ListInvalidError(Exception):
    """The file can't be a list version.

    Attributes:
        reason (Invalid): Why.
        generated (date | None): Its DateGenerated, when readable.
    """

    def __init__(self, reason: Invalid, generated: date | None = None) -> None:
        """Keep the reason and any readable date.

        Args:
            reason (Invalid): Why.
            generated (date | None): Its DateGenerated, when readable.
        """
        super().__init__(reason.value)
        self.reason = reason
        self.generated = generated


class ConcurrentWorkError(Exception):
    """Another load or run holds the lock: this one wrote nothing."""


class SupersededRunError(Exception):
    """A newer list load came first: the run's results are stale and nothing was written."""


@dataclass(frozen=True, slots=True)
class ParsedList:
    """A file that validated.

    Attributes:
        generated (date): DateGenerated.
        entries (tuple[Entry, ...]): By Unique ID.
        names (int): Every name counted, Latin and non-Latin.
    """

    generated: date
    entries: tuple[Entry, ...]
    names: int


@dataclass(frozen=True, slots=True)
class SchemaFile:
    """The published XSD given for a file.

    Attributes:
        path (str): Where the operator read it from, as given.
        data (bytes): Its bytes.
    """

    path: str
    data: bytes

    @property
    def sha256(self) -> str:
        """Return the schema's digest.

        Returns:
            str: SHA-256, hex.
        """
        return hashlib.sha256(self.data).hexdigest()


Parser = Callable[[bytes, bytes | None], ParsedList]
"""Parse and validate a file against its published XSD, or fields only for None."""


@dataclass(frozen=True, slots=True)
class LoadRequest:
    """One load, ready to record.

    Attributes:
        sha256 (str): The file's digest.
        validation (Validation): The path taken.
        schema (SchemaFile | None): The published XSD, for that path.
        generated (date | None): DateGenerated, when readable.
        parsed (ParsedList | None): The entries, when it validated.
        reason (Invalid | None): Why it failed, when it did.
    """

    sha256: str
    validation: Validation
    schema: SchemaFile | None
    generated: date | None
    parsed: ParsedList | None
    reason: Invalid | None


@dataclass(frozen=True, slots=True)
class LoadOutcome:
    """What a load did.

    Attributes:
        action (Action): Activated, reactivated, failed, refused or a no-op.
        sequence (int | None): The attempt written; None when none was.
        list_id (UUID | None): The version now active, if any.
        generated (date | None): The file's DateGenerated, when readable.
        reason (Invalid | None): Why it failed.
        entries (int): Entries in the version, when one is active.
    """

    action: Action
    sequence: int | None
    list_id: UUID | None
    generated: date | None
    reason: Invalid | None = None
    entries: int = 0


@dataclass(frozen=True, slots=True)
class ActiveList:
    """The list a run screens against, or why there is none.

    Attributes:
        sequence (int | None): The latest attempt.
        list_id (UUID | None): Its version, when it succeeded.
        generated (date | None): That version's DateGenerated.
        reason (Reason | None): ``NO_ACTIVE_LIST`` or ``LIST_INVALID`` when none.
    """

    sequence: int | None
    list_id: UUID | None
    generated: date | None = None
    reason: Reason | None = None


class SanctionStore(Protocol):
    """The shared list tables."""

    async def record(self, request: LoadRequest) -> LoadOutcome:
        """Record one load under the load lock, as :func:`decide` rules."""
        ...

    async def active(self) -> ActiveList:
        """Return the active list, or why there is none."""
        ...

    async def entries(self, list_id: UUID) -> list[Entry]:
        """Return a version's entries."""
        ...


class ListLoader:
    """Load one list file."""

    def __init__(self, store: SanctionStore, parse: Parser) -> None:
        """Keep the store and the parser.

        Args:
            store (SanctionStore): The list tables.
            parse (Parser): The XML parser.
        """
        self._store = store
        self._parse = parse

    async def load(self, data: bytes, schema: SchemaFile | None) -> LoadOutcome:
        """Validate a file and record the attempt.

        Args:
            data (bytes): The file as downloaded.
            schema (SchemaFile | None): Its published XSD; None only when none is
                published for it (field-only validation).

        Returns:
            LoadOutcome: What happened.

        Raises:
            ConcurrentWorkError: Another load is running; nothing was written.
        """
        sha256 = hashlib.sha256(data).hexdigest()
        validation = Validation.PUBLISHED_SCHEMA if schema else Validation.FIELDS_ONLY
        try:
            parsed = self._parse(data, schema.data if schema else None)
        except ListInvalidError as exc:
            request = LoadRequest(sha256, validation, schema, exc.generated, None, exc.reason)
        else:
            request = LoadRequest(sha256, validation, schema, parsed.generated, parsed, None)
        return await self._store.record(request)


@dataclass(frozen=True, slots=True)
class SupplierResult:
    """One supplier's result in a run.

    Attributes:
        supplier_id (UUID): The supplier.
        result (Result): Strong, Possible, Not screened or No match.
        direct (tuple[CheckState, Reason | None]): The direct check.
        identity (tuple[CheckState, Reason | None]): The identity check.
        related (tuple[CheckState, Reason | None]): Officers and PSCs.
        hits (tuple[Hit, ...]): Its hits, direct and related.
        company_number (str | None): The linked company the related check read.
    """

    supplier_id: UUID
    result: Result
    direct: tuple[CheckState, Reason | None]
    identity: tuple[CheckState, Reason | None]
    related: tuple[CheckState, Reason | None]
    hits: tuple[Hit, ...] = ()
    company_number: str | None = None


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One run, ready to write.

    Attributes:
        run_id (UUID): The run.
        active (ActiveList): The list screened against, or why none.
        scope (str): ``ALL`` or ``SUPPLIER``.
        started_at (datetime): When it started.
        results (tuple[SupplierResult, ...]): By supplier id.
    """

    run_id: UUID
    active: ActiveList
    scope: str
    started_at: datetime
    results: tuple[SupplierResult, ...]

    def count(self, result: Result) -> int:
        """Count suppliers with one result.

        Args:
            result (Result): The result.

        Returns:
            int: How many.
        """
        return sum(r.result is result for r in self.results)


@dataclass(frozen=True, slots=True)
class LatestResult:
    """A supplier's checks in its latest result.

    Attributes:
        reason (Reason | None): Why the direct check wasn't screened; None when complete.
        list_id (UUID | None): The list version it ran against.
        related (CheckState): The related check's state.
        related_reason (Reason | None): Why it wasn't screened.
        company_number (str | None): The linked company the related check read.
    """

    reason: Reason | None
    list_id: UUID | None
    related: CheckState = CheckState.NOT_SCREENED
    related_reason: Reason | None = None
    company_number: str | None = None


@dataclass(frozen=True, slots=True)
class RelatedParty:
    """One active officer or PSC of a company, as the register reports it.

    Attributes:
        kind (str): ``OFFICER`` or ``PSC``.
        key (str): Stable within the supplier: the company number and register id.
        forms (tuple[str, ...]): The reported names.
        role (str): The officer role or PSC kind.
        person (bool): A person; otherwise a company or other legal person.
        band (tuple[str, ...]): Natures of control, for a PSC.
        source_date (date | None): Appointed or notified on.
        birth_month (str | None): A person's ``YYYY-MM``.
        nationality (str | None): A person's nationality.
        company_number (str | None): A corporate party's registration number.
        postcode (str | None): A corporate party's postcode.
    """

    kind: str
    key: str
    forms: tuple[str, ...]
    role: str
    person: bool
    band: tuple[str, ...] = ()
    source_date: date | None = None
    birth_month: str | None = None
    nationality: str | None = None
    company_number: str | None = None
    postcode: str | None = None

    def subject(self) -> Subject:
        """Return the party as a screening subject.

        Returns:
            Subject: Its names, identifiers and relationship.
        """
        return Subject(
            self.key, self.forms, self.company_number, self.postcode, self.kind, self.person,
            self.birth_month, self.nationality,
            Relationship(self.role, self.band, self.source_date),
        )  # fmt: skip


@dataclass(frozen=True, slots=True)
class RelatedParties:
    """A company's active officers and PSCs.

    Attributes:
        parties (tuple[RelatedParty, ...]): Every one read.
        incomplete (bool): Something wasn't read or can't be screened: a page limit, a
            PSC known to exist but not identified or confirmed, a super-secure PSC, or no
            PSC and no statement that there is none.
        failure (Reason | None): Why a read failed, with what came before it kept.
    """

    parties: tuple[RelatedParty, ...]
    incomplete: bool
    failure: Reason | None = None


class RelatedRegistry(Protocol):
    """Officers and PSCs of a company, through the shared request limits."""

    async def related(self, number: str, supplier: UUID) -> RelatedParties:
        """Read a company's active officers, PSCs and PSC statements.

        Raises:
            LookupFailedError: No key, rate-limited, unavailable or past the cap.
        """
        ...


@dataclass(frozen=True, slots=True)
class CaseHead:
    """An existing case, as a run finds it.

    Attributes:
        case_id (UUID): The case.
        version (int): Its version.
        digest (str): Its head hit's evidence digest.
        listed (bool): Whether this run's list already gave a hit with the head's
            evidence.
    """

    case_id: UUID
    version: int
    digest: str
    listed: bool


@dataclass(frozen=True, slots=True)
class PlannedHit:
    """One hit row to write.

    Attributes:
        hit_id (UUID): The new hit.
        case_id (UUID): Its case.
        supplier_id (UUID): The supplier.
        hit (Hit): The hit.
        new_case (bool): The case is new (status OPEN, version 1).
        moves_head (bool): An existing case's head moves here (version + 1, reopened).
        version (int): The case's version after this hit.
    """

    hit_id: UUID
    case_id: UUID
    supplier_id: UUID
    hit: Hit
    new_case: bool
    moves_head: bool
    version: int


def subject_key(supplier_id: UUID) -> str:
    """Return the subject key of a supplier screened as itself.

    Args:
        supplier_id (UUID): The supplier.

    Returns:
        str: Its key.
    """
    return str(supplier_id)


def key_of(supplier_id: UUID, hit: Hit) -> str:
    """Return the case key of a supplier's own hit.

    Args:
        supplier_id (UUID): The supplier.
        hit (Hit): The hit.

    Returns:
        str: The case key.
    """
    key = hit.subject_key or subject_key(supplier_id)
    return case_key(str(supplier_id), hit.subject_kind, key, hit.entry.unique_id)


def plan_hits(record: RunRecord, heads: dict[str, CaseHead]) -> list[PlannedHit]:
    """Decide the case and hit rows a run writes.

    A new key opens a case. Changed evidence adds a hit and moves the head, so the
    version goes up by one and the case reopens, even on the same list (a new link, a
    better alias). The same evidence adds a hit only from a list that hasn't given it
    yet, without moving the head; a replay adds nothing.

    Args:
        record (RunRecord): The run.
        heads (dict[str, CaseHead]): Existing cases by key.

    Returns:
        list[PlannedHit]: The rows, in result order.
    """
    planned: list[PlannedHit] = []
    keys: set[str] = set()
    for result in record.results:
        for hit in result.hits:
            key = key_of(result.supplier_id, hit)
            if key in keys:
                continue  # a party the register repeated: one case, never a second insert
            keys.add(key)
            head = heads.get(key)
            if head is None:
                planned.append(
                    PlannedHit(uuid4(), uuid4(), result.supplier_id, hit, True, False, 1)
                )
            elif (moves := hit.digest() != head.digest) or not head.listed:
                version = head.version + 1 if moves else head.version
                planned.append(
                    PlannedHit(uuid4(), head.case_id, result.supplier_id, hit, False, moves,
                               version)
                )  # fmt: skip
    return planned


@dataclass(frozen=True, slots=True)
class RunSummary:
    """What a run wrote.

    Attributes:
        run_id (UUID): The run.
        active (ActiveList): The list, or why none.
        counts (dict[Result, int]): Suppliers by result.
        new_cases (int): Cases opened.
        new_hits (int): Hit rows added.
        moved (int): Existing cases whose evidence changed.
        results (tuple[SupplierResult, ...]): Per supplier.
    """

    run_id: UUID
    active: ActiveList
    counts: dict[Result, int]
    new_cases: int
    new_hits: int
    moved: int
    results: tuple[SupplierResult, ...]


@dataclass(frozen=True, slots=True)
class Paid:
    """Payments to a supplier on or after an entry's Date Designated.

    Attributes:
        payments (int): How many.
        total (Decimal): Their sum, as published.
    """

    payments: int
    total: Decimal


class ScreeningStore(Protocol):
    """The tenant's restricted screening tables."""

    async def write_run(self, tenant_id: UUID, record: RunRecord) -> list[PlannedHit]:
        """Write a run, its results, cases and hits in one transaction."""
        ...

    async def latest_results(self, tenant_id: UUID) -> dict[UUID, LatestResult]:
        """Return each screened supplier's checks in its latest result."""
        ...

    async def paid_since(self, tenant_id: UUID, supplier_id: UUID, since: date) -> Paid:
        """Return the supplier's payments on or after a date."""
        ...


_CALL_FAILURES = frozenset(
    {Reason.NO_KEY, Reason.CH_UNAVAILABLE, Reason.CH_RATE_LIMITED, Reason.CH_INCOMPLETE}
)


def _state(identity: Identity) -> tuple[CheckState, Reason | None]:
    return identity.state, identity.reason


class Screener:
    """Screen suppliers against the active list, and list what needs a re-run."""

    def __init__(
        self,
        lists: SanctionStore,
        screening: ScreeningStore,
        companies: CompanyStore,
        resolver: CompanyResolver,
        now: Callable[[], datetime],
        related: RelatedRegistry | None = None,
    ) -> None:
        """Keep the stores.

        Args:
            lists (SanctionStore): The shared list tables.
            screening (ScreeningStore): The tenant's screening tables.
            companies (CompanyStore): Company evidence, for corroborating identifiers.
            resolver (CompanyResolver): Identity states.
            now (Callable[[], datetime]): The clock (aware).
            related (RelatedRegistry | None): Officers and PSCs; None when Companies
                House isn't configured, so the related check is ``NO_KEY``.
        """
        self._lists = lists
        self._screening = screening
        self._companies = companies
        self._resolver = resolver
        self._now = now
        self._related = related

    async def _related_check(
        self,
        supplier: Supplier,
        identity: Identity,
        index: Index | None,
        active: ActiveList,
        read_this_run: dict[str, RelatedParties],
    ) -> tuple[tuple[CheckState, Reason | None], tuple[Hit, ...], str | None]:
        if identity.state is CheckState.NOT_APPLICABLE:
            return (CheckState.NOT_APPLICABLE, None), (), None
        if index is None:
            return (CheckState.NOT_SCREENED, active.reason), (), None
        link = identity.link
        if identity.state is not CheckState.COMPLETE or link is None or link.number is None:
            return (CheckState.NOT_SCREENED, identity.reason or Reason.COMPANY_UNVERIFIED), (), None
        if self._related is None:
            return (CheckState.NOT_SCREENED, Reason.NO_KEY), (), link.number
        # One read per company per run, a failure included; each supplier keeps its hits.
        read = read_this_run.get(link.number)
        if read is None:
            try:
                read = await self._related.related(link.number, supplier.id)
            except LookupFailedError as exc:
                read = RelatedParties((), True, exc.reason)
            read_this_run[link.number] = read
        hits = tuple(h for party in read.parties for h in index.screen(party.subject()))
        if read.failure is not None:
            state: tuple[CheckState, Reason | None] = (CheckState.NOT_SCREENED, read.failure)
        elif read.incomplete:
            state = (CheckState.NOT_SCREENED, Reason.CH_INCOMPLETE)
        else:
            state = (CheckState.COMPLETE, None)
        return state, hits, link.number

    async def _subject(self, tenant_id: UUID, supplier: Supplier, identity: Identity) -> Subject:
        # A non-company keeps an old link as evidence, but its identifiers corroborate nothing.
        link = identity.link if identity.state is not CheckState.NOT_APPLICABLE else None
        number = postcode = None
        if link is not None and link.linked and link.profile_check_id is not None:
            number = link.number
            held = await self._companies.profile(tenant_id, link.profile_check_id)
            postcode = held.postcode if held else None
        return Subject(subject_key(supplier.id), supplier.aliases, number, postcode)

    async def screen(self, tenant_id: UUID, supplier_id: UUID | None) -> RunSummary:
        """Screen one supplier, or all of them, against the active list.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID | None): One supplier; None for every supplier.

        Returns:
            RunSummary: What the run wrote.

        Raises:
            SupplierNotFoundError: The supplier isn't in this tenant.
            ConcurrentWorkError: Another run holds the tenant's lock, or a load is running.
            SupersededRunError: A list load came after this run read the list.
        """
        started = self._now()
        states = await self._resolver.states(tenant_id)
        if supplier_id is not None:
            states = [(s, i) for s, i in states if s.id == supplier_id]
            if not states:
                raise SupplierNotFoundError
        active = await self._lists.active()
        index = Index(await self._lists.entries(active.list_id)) if active.list_id else None
        if index is None:
            direct: tuple[CheckState, Reason | None] = (CheckState.NOT_SCREENED, active.reason)
        else:
            direct = (CheckState.COMPLETE, None)
        results = []
        read_this_run: dict[str, RelatedParties] = {}
        for supplier, identity in states:
            hits: tuple[Hit, ...] = ()
            if index is not None:
                hits = tuple(index.screen(await self._subject(tenant_id, supplier, identity)))
            related, related_hits, number = await self._related_check(
                supplier, identity, index, active, read_this_run
            )
            hits += related_hits
            incomplete = any(
                state is CheckState.NOT_SCREENED for state, _ in (direct, _state(identity), related)
            )
            results.append(
                SupplierResult(supplier.id, overall(hits, incomplete), direct, _state(identity),
                               related, hits, number)
            )  # fmt: skip
        record = RunRecord(
            uuid4(), active, "SUPPLIER" if supplier_id else "ALL", started, tuple(results)
        )
        planned = await self._screening.write_run(tenant_id, record)
        return RunSummary(
            record.run_id, active, {r: record.count(r) for r in Result},
            sum(p.new_case for p in planned), len(planned), sum(p.moves_head for p in planned),
            record.results,
        )  # fmt: skip

    async def paid_while_matched(self, tenant_id: UUID, supplier_id: UUID, hit: Hit) -> Paid | None:
        """Return payments on or after the entry's Date Designated, computed when read.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            hit (Hit): One of its hits.

        Returns:
            Paid | None: None for an undated entry: unknown, never flagged.
        """
        since = hit.entry.designated_on
        if since is None:
            return None
        return await self._screening.paid_since(tenant_id, supplier_id, since)

    async def pending(self, tenant_id: UUID) -> list[Pending]:
        """Return the re-run list: every applicable check not screened, by supplier.

        Identity comes from the current company evidence. The direct check is pending
        with the current list's reason while no list is active, and otherwise with
        ``DIRECT_NOT_RUN`` until the supplier's latest result is complete against the
        active list. An earlier failure's reason is kept in its run, not repeated here.
        The related check, once identity is complete, is pending until the latest result
        completed it against the active list and the current link: with that result's
        Companies House reason when it failed there, otherwise ``RELATED_NOT_RUN``.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            list[Pending]: By supplier id, then reason.
        """
        found = {(p.supplier_id, p.reason) for p in await self._resolver.pending(tenant_id)}
        latest = await self._screening.latest_results(tenant_id)
        active = await self._lists.active()
        rerun = active.reason or Reason.DIRECT_NOT_RUN
        for supplier, identity in await self._resolver.states(tenant_id):
            last = latest.get(supplier.id)
            current = (
                active.list_id is not None and last is not None and last.list_id == active.list_id
            )
            if not (current and last is not None and last.reason is None):
                found.add((supplier.id, rerun))
            link = identity.link
            if identity.state is not CheckState.COMPLETE or link is None or active.list_id is None:
                continue  # identity's own reason, or the list's, already covers it
            same = current and last is not None and last.company_number == link.number
            if same and last is not None and last.related is CheckState.COMPLETE:
                continue
            failed = last.related_reason if same and last is not None else None
            found.add((supplier.id, failed if failed in _CALL_FAILURES else Reason.RELATED_NOT_RUN))
        return [Pending(s, r) for s, r in sorted(found, key=lambda p: (str(p[0]), p[1].value))]


def summary_lines(summary: RunSummary) -> Sequence[str]:
    """Return a run's counts for the operator, without names.

    Args:
        summary (RunSummary): The run.

    Returns:
        Sequence[str]: Lines to print.
    """
    active = summary.active
    listed = (
        f"list {active.generated.isoformat()} (load {active.sequence})"
        if active.list_id and active.generated
        else f"no list: {active.reason.value if active.reason else 'none'}"
    )
    counts = ", ".join(f"{r.value} {summary.counts[r]}" for r in Result)
    return [
        f"run {summary.run_id}: {listed}; suppliers {len(summary.results)}: {counts}",
        f"cases opened {summary.new_cases}; hits added {summary.new_hits}; "
        f"cases with changed evidence {summary.moved}",
    ]
