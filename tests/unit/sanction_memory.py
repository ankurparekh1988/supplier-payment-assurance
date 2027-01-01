"""In-memory list and screening stores, applying the same rules as the SQL stores."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from spa.app.sanctions import (
    ActiveList,
    CaseHead,
    LatestResult,
    LoadOutcome,
    LoadRequest,
    Paid,
    PlannedHit,
    RunRecord,
    SupersededRunError,
    key_of,
    plan_hits,
)
from spa.app.screening import Reason
from spa.domain.sanctions import Action, Agreement, Entry, LoadState, decide


@dataclass
class Version:
    list_id: UUID
    sha256: str
    generated: date
    entries: tuple[Entry, ...]


@dataclass
class Attempt:
    sequence: int
    sha256: str
    list_id: UUID | None
    validation: str
    schema_path: str | None


@dataclass
class MemorySanctionStore:
    """The shared list tables."""

    versions: list[Version] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)

    def _version(self) -> Version | None:
        return max(self.versions, key=lambda v: v.generated) if self.versions else None

    async def record(self, request: LoadRequest) -> LoadOutcome:
        latest = self.attempts[-1] if self.attempts else None
        version = self._version()
        state = LoadState(
            latest.sha256 if latest else None, bool(latest and latest.list_id),
            version.sha256 if version else None, version.generated if version else None,
        )  # fmt: skip
        action = decide(state, request.sha256, request.generated, request.parsed is not None)
        if action is Action.NOOP and latest is not None:
            entries = next(len(v.entries) for v in self.versions if v.list_id == latest.list_id)
            return LoadOutcome(action, latest.sequence, latest.list_id, request.generated,
                               entries=entries)  # fmt: skip
        if action is Action.REFUSED_STALE:
            return LoadOutcome(action, None, latest.list_id if latest else None, request.generated)
        list_id = None
        entries = 0
        if action is Action.REACTIVATED and version is not None:
            list_id, entries = version.list_id, len(version.entries)
        elif action is Action.ACTIVATED and request.parsed is not None:
            list_id = uuid4()
            self.versions.append(
                Version(list_id, request.sha256, request.parsed.generated, request.parsed.entries)
            )
            entries = len(request.parsed.entries)
        sequence = len(self.attempts) + 1
        self.attempts.append(
            Attempt(sequence, request.sha256, list_id, request.validation.value,
                    request.schema.path if request.schema else None)
        )  # fmt: skip
        return LoadOutcome(action, sequence, list_id, request.generated, request.reason, entries)

    async def active(self) -> ActiveList:
        if not self.attempts:
            return ActiveList(None, None, reason=Reason.NO_ACTIVE_LIST)
        latest = self.attempts[-1]
        if latest.list_id is None:
            return ActiveList(latest.sequence, None, reason=Reason.LIST_INVALID)
        generated = next(v.generated for v in self.versions if v.list_id == latest.list_id)
        return ActiveList(latest.sequence, latest.list_id, generated)

    async def entries(self, list_id: UUID) -> list[Entry]:
        return list(next(v.entries for v in self.versions if v.list_id == list_id))


@dataclass
class Case:
    case_id: UUID
    key: str
    supplier_id: UUID
    unique_id: str
    version: int
    head: UUID
    status: str = "OPEN"
    subject_kind: str = "SUPPLIER"


@dataclass
class StoredHit:
    hit_id: UUID
    case_id: UUID
    list_id: UUID
    digest: str
    result: str
    agreed: tuple[Agreement, ...] = ()


@dataclass
class MemoryScreeningStore:
    """One tenant's screening tables, keyed by tenant."""

    runs: dict[UUID, list[RunRecord]] = field(default_factory=dict)
    cases: dict[UUID, dict[str, Case]] = field(default_factory=dict)
    hits: dict[UUID, list[StoredHit]] = field(default_factory=dict)
    payments: dict[tuple[UUID, UUID], list[tuple[date, Decimal]]] = field(default_factory=dict)
    lists: MemorySanctionStore | None = None

    async def write_run(self, tenant_id: UUID, record: RunRecord) -> list[PlannedHit]:
        if (
            self.lists is not None
            and (await self.lists.active()).sequence != record.active.sequence
        ):
            raise SupersededRunError
        self.runs.setdefault(tenant_id, []).append(record)
        cases = self.cases.setdefault(tenant_id, {})
        hits = self.hits.setdefault(tenant_id, [])
        if record.active.list_id is None:
            return []
        digests = {h.hit_id: h.digest for h in hits}
        heads = {
            key: CaseHead(c.case_id, c.version, digests[c.head],
                          any(h.case_id == c.case_id and h.list_id == record.active.list_id
                              and h.digest == digests[c.head] for h in hits))
            for key, c in cases.items()
        }  # fmt: skip
        planned = plan_hits(record, heads)
        for p in planned:
            key = key_of(p.supplier_id, p.hit)
            if p.new_case:
                cases[key] = Case(p.case_id, key, p.supplier_id, p.hit.entry.unique_id, 1, p.hit_id,
                                  subject_kind=p.hit.subject_kind)  # fmt: skip
            elif p.moves_head:
                case = cases[key]
                case.head, case.version, case.status = p.hit_id, p.version, "OPEN"
            hits.append(StoredHit(p.hit_id, p.case_id, record.active.list_id, p.hit.digest(),
                                  p.hit.result.value, p.hit.agreed))  # fmt: skip
        return planned

    async def latest_results(self, tenant_id: UUID) -> dict[UUID, LatestResult]:
        found: dict[UUID, LatestResult] = {}
        for record in self.runs.get(tenant_id, []):
            for r in record.results:
                found[r.supplier_id] = LatestResult(
                    r.direct[1], record.active.list_id, r.related[0], r.related[1],
                    r.company_number,
                )  # fmt: skip
        return found

    async def paid_since(self, tenant_id: UUID, supplier_id: UUID, since: date) -> Paid:
        paid = [a for d, a in self.payments.get((tenant_id, supplier_id), []) if d >= since]
        return Paid(len(paid), sum(paid, Decimal(0)))
