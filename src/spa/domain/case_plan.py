"""The case build plan: lineage, batches, digests, caps and the tenant aggregate (FR-6).

One build computes one immutable plan from pinned evidence and pinned case state, then
publishes it batch by batch. Lineage is decided by shared payments, never by anchor:

- **Active candidates** (identity): open cases (``REVIEW_REQUIRED``, ``INCOMPLETE``, or
  ``SUPERSEDED`` without an absorber) whose head revision shares a member. The first one
  in claim order continues; the other unclaimed ones are absorbed.
- **Decided history** (lineage): every decided case whose decided revision shares a
  member, linked whether or not another case already links it. A component equal to a
  decided revision, with no active candidate, is represented by that decision.

Decisions are never reopened or carried to changed evidence. All limits are provisional
operational assumptions: beyond one, the plan is refused before anything is written.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.cases import (
    CASE_TYPE,
    CaseInvariantError,
    Component,
    Exposure,
    MemberReversal,
    MemberStatus,
    RevisionContent,
)
from spa.domain.states import CaseState

_OPEN: Final = frozenset({CaseState.REVIEW_REQUIRED, CaseState.INCOMPLETE, CaseState.SUPERSEDED})
_LIVE: Final = frozenset({CaseState.REVIEW_REQUIRED, CaseState.INCOMPLETE})
_NOT_COMPLETE: Final = frozenset(
    {
        MemberReversal.CONTESTED,
        MemberReversal.AMBIGUOUS_CREDIT,
        MemberReversal.INCOMPLETE,
        MemberReversal.UNKNOWN,
    }
)
COMPONENT: Final = "COMPONENT"
SUPERSEDE: Final = "SUPERSEDE"


@dataclass(frozen=True, slots=True)
class CaseCaps:
    """Provisional operational limits (documented assumptions, not measured capacity).

    Attributes:
        targets (int): Months per build.
        flags (int): Flags per build.
        component_flags (int): Flags in one component.
        batch_flags (int): Revision flags per batch.
        batch_cases (int): Cases touched per batch.
        batch_rows (int): Rows written per batch, receipt included.
        batches (int): Batches per build.
        decided_per_payment (int): Decided revisions containing one payment.
        links_per_case (int): Decided cases one case links.
        open_cases (int): Open cases of the tenant.
        ids_per_statement (int): Ids in one read statement.
        compute_seconds (float): Budget from the pre-check to the start.
        publish_seconds (float): Budget from the start to the seal.
    """

    targets: int = 36
    flags: int = 20_000
    component_flags: int = 2_000
    batch_flags: int = 2_000
    batch_cases: int = 500
    batch_rows: int = 10_000
    batches: int = 100
    decided_per_payment: int = 8
    links_per_case: int = 64
    open_cases: int = 20_000
    ids_per_statement: int = 1_000
    compute_seconds: float = 240.0
    publish_seconds: float = 360.0


class CaseCapError(Exception):
    """The build is over a limit: refused before any output.

    Attributes:
        reason (str): ``TARGETS``, ``FLAGS``, ``COMPONENT_TOO_LARGE``, ``LINEAGE_LIMIT``,
            ``OPEN_CASES`` or ``BATCHES``.
    """

    def __init__(self, reason: str) -> None:
        """Create the error.

        Args:
            reason (str): Which limit.
        """
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TargetIdentity:
    """One month of the tenant as a build pins it.

    Attributes:
        source (str): Its source.
        period (date): The month.
        version_state (str): ``CURRENT_RESOLVED``, ``CURRENT_UNRESOLVED``, ``PENDING`` or
            ``UNAVAILABLE``.
        manifest_id (UUID | None): Its current version.
        resolution_fingerprint (str | None): Its supplier resolution, when resolved.
        run_id (UUID | None): Its current duplicate run; None makes it a gap target.
    """

    source: str
    period: date
    version_state: str
    manifest_id: UUID | None
    resolution_fingerprint: str | None
    run_id: UUID | None


def _f(value: object) -> bytes:
    return dup.field_bytes(None if value is None else str(value))


def _hex(parts: Iterable[bytes]) -> str:
    return hashlib.sha256(b"".join(parts)).hexdigest()


def target_digest(targets: Sequence[TargetIdentity]) -> str:
    """Return the digest of a complete target set.

    Args:
        targets (Sequence[TargetIdentity]): Every month of the tenant.

    Returns:
        str: SHA-256, hex, over the sorted identities.
    """
    rows = sorted(targets, key=lambda t: (t.source, t.period))
    return _hex(
        _f(t.source) + _f(t.period.isoformat()) + _f(t.version_state) + _f(t.manifest_id)
        + _f(t.resolution_fingerprint) + _f(t.run_id)
        for t in rows
    )  # fmt: skip


@dataclass(frozen=True, slots=True)
class OpenCase:
    """A non-terminal case as pinned at read time.

    Attributes:
        case_id (UUID): The case.
        case_key (str): Its key.
        family (Family): Its family.
        status (CaseState): ``REVIEW_REQUIRED``, ``INCOMPLETE`` or ``SUPERSEDED``.
        version (int): Its version.
        revision_no (int): Its head revision.
        superseded_by (UUID | None): Its absorber; set means it never returns.
        head_members (frozenset[UUID]): Its head revision's payments.
        head_anchor_order (tuple[date, date, int, str]): Its head anchor's canonical order.
        head_digest (str): Its head revision's logical digest.
        linked (frozenset[UUID]): Decided cases it already links.
    """

    case_id: UUID
    case_key: str
    family: object
    status: CaseState
    version: int
    revision_no: int
    superseded_by: UUID | None
    head_members: frozenset[UUID]
    head_anchor_order: tuple[date, date, int, str]
    head_digest: str
    linked: frozenset[UUID]


@dataclass(frozen=True, slots=True)
class DecidedRevision:
    """A decided case's decided revision (immutable).

    Attributes:
        case_id (UUID): The case.
        case_key (str): Its key.
        family (Family): Its family.
        revision_no (int): The revision its final decision names.
        digest (str): That revision's logical digest.
        members (frozenset[UUID]): That revision's payments.
        decision_generation (int): The build generation the decision cited.
    """

    case_id: UUID
    case_key: str
    family: object
    revision_no: int
    digest: str
    members: frozenset[UUID]
    decision_generation: int


@dataclass(frozen=True, slots=True)
class Projection:
    """One case representing one current component in this build.

    Attributes:
        case_id (UUID): The case (new cases get their id in the plan).
        revision_no (int): The revision that is current in this build.
        digest (str): That revision's logical digest.
        links (tuple[UUID, ...]): Decided cases newly linked, sorted.
        content (RevisionContent | None): A new revision to write; None if unchanged.
        new_case_key (str | None): Set when the case is created by this build.
        origin_case_id (UUID | None): For a split piece: the case it split from.
        before (CaseState | None): Status before; None for a new or unchanged case.
        after (CaseState | None): Status after; None when unchanged.
        pinned (tuple[CaseState, int, int] | None): The (status, version, revision_no)
            the plan was computed on; None for new and decided cases.
    """

    case_id: UUID
    revision_no: int
    digest: str
    links: tuple[UUID, ...]
    content: RevisionContent | None
    new_case_key: str | None
    origin_case_id: UUID | None
    before: CaseState | None
    after: CaseState | None
    pinned: tuple[CaseState, int, int] | None


@dataclass(frozen=True, slots=True)
class Supersession:
    """An open case the build supersedes.

    Attributes:
        case_id (UUID): The case.
        superseded_by (UUID | None): Its absorber; None when it lost its evidence.
        before (CaseState): Its status before.
    """

    case_id: UUID
    superseded_by: UUID | None
    before: CaseState


@dataclass(frozen=True, slots=True)
class PlannedBatch:
    """One transaction's worth of the plan.

    Attributes:
        batch_no (int): 1-based, in publication order.
        kind (str): ``COMPONENT`` or ``SUPERSEDE``.
        items (tuple[Projection | Supersession, ...]): Its items, in order.
        rows (int): Rows it writes, receipt included.
        items_digest (str): The digest the database recomputes from the written rows.
    """

    batch_no: int
    kind: str
    items: tuple[Projection | Supersession, ...]
    rows: int
    items_digest: str


@dataclass(frozen=True, slots=True)
class Aggregate:
    """The tenant's potential exposure in current detection evidence.

    Attributes:
        exposure (Exposure): Over union components of both families with a candidate.
        components (int): Those union components.
        incomplete_components (int): Those with incomplete evidence.
    """

    exposure: Exposure
    components: int
    incomplete_components: int


@dataclass(frozen=True, slots=True)
class BuildPlan:
    """One build's immutable plan.

    Attributes:
        generation (int): The build generation.
        batches (tuple[PlannedBatch, ...]): Component batches, then supersession batches.
        plan_digest (str): Over every batch's number, kind, size, rows and items digest.
        totals (Mapping[str, int]): Planned counts the seal checks.
    """

    generation: int
    batches: tuple[PlannedBatch, ...]
    plan_digest: str
    totals: Mapping[str, int]

    @property
    def projections(self) -> tuple[Projection, ...]:
        """Return every projection, in publication order."""
        return tuple(i for b in self.batches for i in b.items if isinstance(i, Projection))

    @property
    def supersessions(self) -> tuple[Supersession, ...]:
        """Return every supersession, in publication order."""
        return tuple(i for b in self.batches for i in b.items if isinstance(i, Supersession))


def case_state_digest(open_cases: Sequence[OpenCase]) -> str:
    """Return the digest of the pinned open-case state.

    Args:
        open_cases (Sequence[OpenCase]): Every non-terminal, non-absorbed case.

    Returns:
        str: SHA-256, hex, over sorted (id, status, version, revision, absorber).
    """
    return case_state_digest_rows(
        (o.case_id, o.status.value, o.version, o.revision_no, o.superseded_by) for o in open_cases
    )


def case_state_digest_rows(rows: Iterable[tuple[UUID, str, int, int, UUID | None]]) -> str:
    """Return the case-state digest from raw (id, status, version, revision, absorber) rows.

    Args:
        rows (Iterable[tuple[UUID, str, int, int, UUID | None]]): One per open case.

    Returns:
        str: SHA-256, hex; equal to ``case_state_digest`` over the same cases.
    """
    ordered = sorted(rows, key=lambda r: str(r[0]))
    return _hex(_f(i) + _f(st) + _f(v) + _f(rev) + _f(by) for i, st, v, rev, by in ordered)


def items_digest(kind: str, items: Sequence[Projection | Supersession]) -> str:
    """Return a batch's items digest, in the encoding the database recomputes.

    Args:
        kind (str): ``COMPONENT`` or ``SUPERSEDE``.
        items (Sequence[Projection | Supersession]): The batch's items.

    Returns:
        str: SHA-256, hex.
    """
    parts = [_f(kind)]
    for item in sorted(items, key=lambda i: str(i.case_id)):
        if isinstance(item, Projection):
            links = ",".join(sorted(str(x) for x in item.links)) or None
            parts += [_f(item.case_id), _f(item.revision_no), _f(item.digest), _f(links)]
        else:
            parts += [_f(item.case_id), _f(item.superseded_by)]
    return _hex(parts)


def row_cost(item: Projection | Supersession) -> int:
    """Return the rows an item writes.

    Args:
        item (Projection | Supersession): The item.

    Returns:
        int: Case insert or update, revision, its seal, flags, lines, links, projection
        and audit for a new revision; projection and links otherwise; three for a
        supersession (its row, the case update and the audit).
    """
    if isinstance(item, Supersession):
        return 3
    if item.content is None:
        return 1 + len(item.links)
    return 5 + len(item.content.flags) + len(item.content.lines) + len(item.links)


def _status(content: RevisionContent) -> CaseState:
    return CaseState.INCOMPLETE if content.reasons else CaseState.REVIEW_REQUIRED


def _check_caps(
    comps: Sequence[tuple[Component, RevisionContent | None]],
    open_cases: Sequence[OpenCase],
    decided: Sequence[DecidedRevision],
    caps: CaseCaps,
) -> None:
    if sum(len(c.flags) for c, _ in comps) > caps.flags:
        raise CaseCapError("FLAGS")
    if any(len(c.flags) > caps.component_flags for c, _ in comps):
        raise CaseCapError("COMPONENT_TOO_LARGE")
    if len(open_cases) > caps.open_cases:
        raise CaseCapError("OPEN_CASES")
    per_payment = Counter(m for d in decided for m in d.members)
    if per_payment and max(per_payment.values()) > caps.decided_per_payment:
        raise CaseCapError("LINEAGE_LIMIT")


def plan(
    *,
    tenant_id: UUID,
    generation: int,
    components: Sequence[tuple[Component, RevisionContent | None]],
    open_cases: Sequence[OpenCase],
    decided: Sequence[DecidedRevision],
    caps: CaseCaps,
    new_id: Callable[[], UUID],
) -> BuildPlan:
    """Compute one build's plan: lineage, batches, digests and totals.

    Args:
        tenant_id (UUID): The tenant.
        generation (int): The generation the build will start as.
        components (Sequence[tuple[Component, RevisionContent | None]]): Every
            component, with its content when it has a candidate (None otherwise).
        open_cases (Sequence[OpenCase]): Every non-terminal case of the tenant, absorbed
            ones included (they are never candidates).
        decided (Sequence[DecidedRevision]): Decided revisions sharing a member with any
            component.
        caps (CaseCaps): The limits.
        new_id (Callable[[], UUID]): Ids for new cases, called in processing order.

    Returns:
        BuildPlan: The plan.

    Raises:
        CaseCapError: A limit is exceeded; nothing may be written.
    """
    _check_caps(components, open_cases, decided, caps)
    ordered = sorted(components, key=lambda x: (x[0].family.value, x[0].anchor_order))
    claimed: set[UUID] = set()
    absorbed: list[Supersession] = []
    projections: list[Projection] = []
    for component, content in ordered:
        if content is None:
            continue
        members, family = component.members, component.family
        active = [
            o for o in open_cases
            if o.family == family and o.superseded_by is None and o.status in _OPEN
            and o.head_members & members
        ]  # fmt: skip
        history = [d for d in decided if d.family == family and d.members & members]
        if not active:
            equal = [d for d in history if d.digest == content.digest]
            if equal:
                d = max(equal, key=lambda d: (d.decision_generation, d.case_key))
                projections.append(
                    Projection(d.case_id, d.revision_no, d.digest, (), None, None, None,
                               None, None, None)
                )  # fmt: skip
                continue
        unclaimed = sorted(
            (o for o in active if o.case_id not in claimed),
            key=lambda o: (o.status is CaseState.SUPERSEDED, o.head_anchor_order, o.case_key),
        )
        already = unclaimed[0].linked if unclaimed else frozenset()
        links = tuple(sorted((d.case_id for d in history if d.case_id not in already), key=str))
        if len(already) + len(links) > caps.links_per_case:
            raise CaseCapError("LINEAGE_LIMIT")
        after = _status(content)
        if unclaimed:
            cont, rest = unclaimed[0], unclaimed[1:]
            claimed.update(o.case_id for o in unclaimed)
            absorbed += [Supersession(o.case_id, cont.case_id, o.status) for o in rest]
            pinned = (cont.status, cont.version, cont.revision_no)
            if content.digest == cont.head_digest and cont.status is not CaseState.SUPERSEDED:
                projections.append(
                    Projection(cont.case_id, cont.revision_no, cont.head_digest, links, None,
                               None, None, None, None, pinned)
                )  # fmt: skip
            else:
                projections.append(
                    Projection(cont.case_id, cont.revision_no + 1, content.digest, links,
                               content, None, None, cont.status, after, pinned)
                )  # fmt: skip
            continue
        origin = min(active, key=lambda o: (o.head_anchor_order, o.case_key), default=None)
        key = hashlib.sha256(
            b"".join(
                _f(x) for x in (tenant_id, CASE_TYPE, family.value, component.anchor, generation)
            )
        ).hexdigest()
        projections.append(
            Projection(new_id(), 1, content.digest, links, content, key,
                       origin.case_id if origin else None, None, after, None)
        )  # fmt: skip
    unsupported = [
        Supersession(o.case_id, None, o.status)
        for o in open_cases
        if o.superseded_by is None and o.status in _LIVE and o.case_id not in claimed
    ]
    supersessions = sorted([*absorbed, *unsupported], key=lambda s: str(s.case_id))
    batches = _pack(projections, supersessions, caps)
    if len(batches) > caps.batches:
        raise CaseCapError("BATCHES")
    digest = _hex(
        [_f(generation)]
        + [_f(b.batch_no) + _f(b.kind) + _f(len(b.items)) + _f(b.rows) + _f(b.items_digest)
           for b in batches]
    )  # fmt: skip
    totals = {
        "projections": len(projections),
        "new_cases": sum(1 for p in projections if p.new_case_key is not None),
        "revisions": sum(1 for p in projections if p.content is not None),
        "links": sum(len(p.links) for p in projections),
        "supersessions": len(supersessions),
        "absorbed": len(absorbed),
        "batches": len(batches),
    }
    return BuildPlan(generation, tuple(batches), digest, totals)


def _pack(
    projections: Sequence[Projection], supersessions: Sequence[Supersession], caps: CaseCaps
) -> list[PlannedBatch]:
    batches: list[PlannedBatch] = []

    def close(kind: str, items: list[Projection | Supersession], rows: int) -> None:
        if items:
            n = len(batches) + 1
            batches.append(PlannedBatch(n, kind, tuple(items), rows + 1,
                                        items_digest(kind, items)))  # fmt: skip

    for kind, group in ((COMPONENT, projections), (SUPERSEDE, supersessions)):
        items: list[Projection | Supersession] = []
        rows = flags = 0
        for item in group:
            cost = row_cost(item)
            f = len(item.content.flags) if isinstance(item, Projection) and item.content else 0
            if cost + 1 > caps.batch_rows or f > caps.batch_flags:
                raise CaseCapError("COMPONENT_TOO_LARGE")
            full = (
                rows + cost + 1 > caps.batch_rows
                or flags + f > caps.batch_flags
                or len(items) + 1 > caps.batch_cases
            )
            if full:
                close(kind, items, rows)
                items, rows, flags = [], 0, 0
            items.append(item)
            rows += cost
            flags += f
        close(kind, items, rows)
    return batches


def aggregate(
    components: Sequence[tuple[Component, RevisionContent | None]],
    statuses: Mapping[UUID, MemberStatus],
) -> Aggregate:
    """Return the tenant aggregate over union components of both families.

    A payment in two families counts once, each credit once; union components without a
    candidate add nothing. Never a sum of case exposures.

    Args:
        components (Sequence[tuple[Component, RevisionContent | None]]): Every component
            of both families, with content when it has a candidate.
        statuses (Mapping[UUID, MemberStatus]): Member statuses.

    Returns:
        Aggregate: The exposure and its counts.

    Raises:
        CaseInvariantError: ``MIXED_AMOUNT`` if a union component has two amounts.
    """
    parent: dict[UUID, UUID] = {}

    def find(x: UUID) -> UUID:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for component, _ in components:
        ids = sorted(component.members, key=str)
        for pid in ids:
            parent.setdefault(pid, pid)
        for pid in ids[1:]:
            ra, rb = find(ids[0]), find(pid)
            if ra != rb:
                parent[max(ra, rb, key=str)] = min(ra, rb, key=str)
    groups: dict[UUID, list[tuple[Component, RevisionContent | None]]] = {}
    for item in components:
        groups.setdefault(find(next(iter(item[0].members))), []).append(item)
    total, count, incomplete = Exposure.zero(), 0, 0
    for root in sorted(groups, key=str):
        items = groups[root]
        if not any(c.has_candidate for c, _ in items):
            continue
        amounts = {c.amount for c, _ in items}
        if len(amounts) != 1:
            raise CaseInvariantError("MIXED_AMOUNT")
        members = set().union(*(c.members for c, _ in items))
        m = sum(1 for p in members if statuses[p].status is MemberReversal.MATCHED)
        a = Exposure(amounts.pop())
        total = total + a.times(len(members) - 1 - m)
        count += 1
        if any(statuses[p].status in _NOT_COMPLETE for p in members) or any(
            content is not None and content.reasons for _, content in items
        ):
            incomplete += 1
    return Aggregate(total, count, incomplete)
