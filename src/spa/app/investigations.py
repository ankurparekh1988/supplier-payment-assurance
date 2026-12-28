"""Investigations: request, read, per-tenant selection and the two queue handlers.

A person asks for an AI investigation of a case. Requests wait in the investigation
table in priority order; each tenant has at most one in flight, and only that one has an
outbox event. Every path that frees the slot selects the next in the same transaction:
a terminal outcome, a refusal and a dead task alike.

``selected_outbox_id`` names the outbox row that currently owns an investigation. The
first event (``investigation_requested``) claims the run's budget in the ledger and, in
the transaction that commits RUNNING, inserts the second (``investigation_run``) and
moves ownership to it. A stale, replayed or superseded event fails that guard and
changes nothing. Ledger calls happen in ``prepare``, never inside a database
transaction; publication happens after commit, or by the outbox sweep.

Until the agent exists (SPA-24) a run is claimed and closed with nothing spent, so its
whole encumbrance returns and the outcome is ``INCOMPLETE(agent_not_available)``.
Nothing here reports a case as investigated.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from uuid import UUID, uuid4

from spa.app.authz import HumanIdentity, Permission, Principal, Role
from spa.app.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
    VersionConflictError,
)
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.app.spend import Refused
from spa.app.spend_runs import (
    Claimed,
    ClaimUnavailableError,
    Closed,
    Deferred,
    Runs,
    Takeover,
    TakeoverKind,
)
from spa.app.tasks import EffectScope, Handler, HandlerFailedError, Lease, Task
from spa.domain.envelope import Envelope
from spa.domain.ledger import run_id
from spa.domain.states import INVESTIGATION, Actor, InvestigationState

if TYPE_CHECKING:
    from spa.app.identity import IdentityService

logger = logging.getLogger(__name__)

REQUESTED: Final = "investigation_requested"
"""The first event: claim the run's budget, then hand over to the run event."""
RUN: Final = "investigation_run"
"""The second event: take the run over, run it (no agent before SPA-24), close it."""
MAX_RETRIES: Final = 2
"""Transient claim failures retried before ``FAILED(ledger_unavailable)``."""
CLOSE_RETRIES: Final = 2
"""Retries of a run close lost to a transient storage failure (design §8.6)."""
SEVERITY_RANK: Final = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}

_V = InvestigationState
ACTIVE: Final = frozenset({_V.QUEUED, _V.RUNNING})


@dataclass(frozen=True, slots=True)
class Investigation:
    """One investigation row, as locked or read.

    Attributes:
        tenant_id (UUID): Its tenant.
        id (UUID): The investigation.
        case_id (UUID): Its case.
        state (InvestigationState): Its state.
        run_no (int): The run (a re-request starts the next).
        attempt (int): Transient retries of this run's claim so far.
        in_flight (bool): Whether it holds the tenant's slot.
        selected_outbox_id (UUID | None): The outbox row that owns it now.
        reason_code (str | None): A safe reason for a failed or incomplete outcome.
        requester_directory (UUID): The requester's directory.
        requester_oid (UUID): The requester's object id.
        requested_at (datetime | None): When the current run was requested.
    """

    tenant_id: UUID
    id: UUID
    case_id: UUID
    state: InvestigationState
    run_no: int
    attempt: int
    in_flight: bool
    selected_outbox_id: UUID | None
    reason_code: str | None
    requester_directory: UUID
    requester_oid: UUID
    requested_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RequestKey:
    """An accepted request key: the case and run it created (kept, insert-only).

    Attributes:
        case_id (UUID): The case requested.
        investigation_id (UUID): Its investigation.
        run_no (int): The run the request queued.
    """

    case_id: UUID
    investigation_id: UUID
    run_no: int


@dataclass(frozen=True, slots=True)
class CasePriority:
    """What a request copies from the visible case: its class and triage order.

    Attributes:
        restricted_class (str): The case's class (SCREENING goes first).
        severity (str): The head revision's severity.
        exposure (Decimal): The head revision's exposure.
    """

    restricted_class: str
    severity: str
    exposure: Decimal


@dataclass(frozen=True, slots=True)
class DraftProjection:
    """A published draft as its requester may read it, with its currency.

    Attributes:
        assessment (str): The assessment code.
        claims (Sequence[Mapping[str, Any]]): Rendered claims.
        reasoning (Sequence[Mapping[str, Any]]): Rendered reasoning, citing claims by id.
        missing (Sequence[Mapping[str, Any]]): What is missing, as labels.
        next_steps (Sequence[Mapping[str, Any]]): Next steps, as labels.
        limitations (Sequence[Mapping[str, Any]]): Limitations, as labels.
        model (str): The model that produced it.
        prompt_version (str): The prompt it answered.
        generated_at (datetime): When it was generated.
        revision_no (int): The case revision it describes.
        current (bool): Whether the case still has the draft's revision, build and version.
    """

    assessment: str
    claims: Sequence[Mapping[str, Any]]
    reasoning: Sequence[Mapping[str, Any]]
    missing: Sequence[Mapping[str, Any]]
    next_steps: Sequence[Mapping[str, Any]]
    limitations: Sequence[Mapping[str, Any]]
    model: str
    prompt_version: str
    generated_at: datetime
    revision_no: int
    current: bool


Content = Literal["available", "permission_required", "out_of_date"]
"""What a drafted run's reader gets: the draft, or why it is withheld."""


@dataclass(frozen=True, slots=True)
class InvestigationView:
    """What ``GET`` and ``POST`` return: never a claim that the case was investigated.

    Attributes:
        case_id (UUID): The case.
        state (str): ``NOT_REQUESTED`` or the investigation's state.
        run_no (int): The current run (0 when never requested).
        reason_code (str | None): A safe reason code, if any.
        replayed (bool): The idempotency key had already made this request.
        content (Content | None): For a read of a drafted run, whether its draft is here.
        current (bool | None): For a reader of the draft, whether it matches the case now.
        draft (DraftProjection | None): The draft, only when ``content`` is ``available``.
        requested_at (datetime | None): When the current run was requested.
        requested_by_you (bool | None): Whether the reader requested it; never who did.
    """

    case_id: UUID
    state: str
    run_no: int
    reason_code: str | None
    replayed: bool = False
    content: Content | None = None
    current: bool | None = None
    draft: DraftProjection | None = None
    requested_at: datetime | None = None
    requested_by_you: bool | None = None


class InvestigationRows(Protocol):
    """Investigation rows in the caller's transaction (request, worker or admin)."""

    async def lock_slot(self, tenant_id: UUID) -> None:
        """Serialize the tenant's slot changes; taken before any row or outbox lock."""

    async def lock(self, tenant_id: UUID, investigation_id: UUID) -> Investigation | None:
        """The investigation, locked ``FOR UPDATE``, or None."""

    async def by_case(self, case_id: UUID) -> Investigation | None:
        """The case's investigation, locked ``FOR UPDATE``, or None."""

    async def published_draft(self, row: Investigation, rid: UUID) -> DraftProjection | None:
        """The run's published draft and its currency, if this person requested it."""

    async def by_key(self, directory: UUID, oid: UUID, key: UUID) -> RequestKey | None:
        """What this person's idempotency key requested in this tenant, if anything."""

    async def record_key(self, row: Investigation, key: UUID) -> None:
        """Keep an accepted key against the case and run it queued."""

    async def case_priority(self, case_id: UUID) -> CasePriority | None:
        """The visible case's class, severity and exposure; None if not visible."""

    async def insert(self, row: Investigation, priority: CasePriority, pseudonym: str) -> None:
        """Insert a new QUEUED investigation."""

    async def requeue(self, row: Investigation, priority: CasePriority, pseudonym: str) -> None:
        """Queue a finished investigation again as its next run."""

    async def task(self, event_type: str, row: Investigation) -> Envelope:
        """Insert the outbox row for ``row``'s current run and attempt, for its requester."""

    async def own(self, row: Investigation, state: InvestigationState, outbox_id: UUID) -> None:
        """Set the state and attempt, keep the slot, and move ownership to ``outbox_id``."""

    async def finish(
        self, row: Investigation, state: InvestigationState, reason: str | None
    ) -> None:
        """Record a terminal outcome and free the slot."""

    async def select_next(self, tenant_id: UUID) -> Envelope | None:
        """Give the slot to the next waiting investigation, if free; its new event."""


RowsFor = Callable[[EffectScope], InvestigationRows]
"""Investigation rows on a worker or recovery transaction's connection."""
ReadRows = Callable[[UUID], AbstractAsyncContextManager[InvestigationRows]]
"""A short transaction on the worker identity in a tenant, for ``prepare``'s read."""
OpenRuns = Callable[[], AbstractAsyncContextManager[Runs]]
"""The ledger's run operations, for one delivery."""
Publish = Callable[[Envelope], Awaitable[object]]
"""Best-effort send of a committed row's wake-up (the fast path)."""


@dataclass(frozen=True, slots=True)
class RunResult:
    """What the agent runner decided for a started run, before the ledger close.

    Attributes:
        outcome (str): ``DRAFTED`` (its candidate is written), ``INCOMPLETE`` or ``FAILED``.
        reason (str | None): The safe reason code; None for ``DRAFTED``.
        stop_unverified (bool): A mismatch stop wasn't read back: after the close the
            delivery ends as a counted failure, so it shows as failed (design §6.4).
    """

    outcome: str
    reason: str | None
    stop_unverified: bool = False


@dataclass(frozen=True, slots=True)
class RunRequest:
    """The trusted request fields of a started run, as the handler read them under its lock.

    Attributes:
        tenant_id (UUID): The tenant.
        case_id (UUID): The case.
        run_no (int): The run number the request created.
        requester_directory (UUID): The requester's directory.
        requester_oid (UUID): The requester's object id.
    """

    tenant_id: UUID
    case_id: UUID
    run_no: int
    requester_directory: UUID
    requester_oid: UUID

    @classmethod
    def of(cls, row: Investigation) -> "RunRequest":
        """The request fields of a locked investigation row.

        Args:
            row (Investigation): The row ``prepare`` locked.

        Returns:
            RunRequest: Its tenant, case, run number and requester.
        """
        return cls(row.tenant_id, row.case_id, row.run_no, row.requester_directory,
                   row.requester_oid)  # fmt: skip


class AgentRunner(Protocol):
    """Runs the agent for one started run, in ``prepare``. Composed by ``spa.jobs``."""

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        """Run the investigation; its candidate, if any, is written by a fenced step.

        ``request`` holds the locked row's trusted fields; ``runs`` is this delivery's
        ledger, the only one whose gate and run authority the run may use.
        """


class Publisher(Protocol):
    """Publishes a run's candidate inside apply. Implemented over the case file."""

    async def publish(
        self, scope: EffectScope, row: Investigation, rid: UUID
    ) -> tuple[InvestigationState, str | None]:
        """Check the persisted binding and the head, then publish; the outcome to finish."""


def dedup_key(event_type: str, row: Investigation) -> str:
    """The outbox dedup key for one event of one run attempt (unique in the tenant).

    Args:
        event_type (str): ``REQUESTED`` or ``RUN``.
        row (Investigation): The investigation, at the run and attempt the event is for.

    Returns:
        str: ``investigation:<id>:<run_no>:<attempt>:<event>``.
    """
    return f"investigation:{row.id}:{row.run_no}:{row.attempt}:{event_type}"


def owns(row: Investigation | None, task: Task, state: InvestigationState) -> bool:
    """The stale guard: this event still owns the investigation in ``state``.

    Tenant and investigation come from the task's verified row, run and attempt from
    its dedup key, and ownership from ``selected_outbox_id``, which moves atomically.

    Args:
        row (Investigation | None): The investigation, as locked or read.
        task (Task): The event.
        state (InvestigationState): The state the event expects.

    Returns:
        bool: Whether the event may change it.
    """
    envelope = task.envelope
    return (
        row is not None
        and (row.tenant_id, row.id) == (envelope.tenant_id, task.subject_id)
        and row.state is state
        and row.in_flight
        and row.selected_outbox_id == envelope.outbox_id
        and dedup_key(envelope.event_type, row) == envelope.dedup_key
    )


async def finish(
    rows: InvestigationRows, row: Investigation, state: InvestigationState, reason: str | None
) -> Envelope | None:
    """Record a terminal outcome, free the slot and select the tenant's next.

    Args:
        rows (InvestigationRows): In the caller's transaction, slot already locked.
        row (Investigation): The locked investigation.
        state (InvestigationState): The outcome.
        reason (str | None): Its safe reason code.

    Returns:
        Envelope | None: The next investigation's new event, if one was selected.
    """
    INVESTIGATION.transition(row.state, state, Actor.SYSTEM)
    await rows.finish(row, state, reason)
    return await rows.select_next(row.tenant_id)


def _refuse_auditors(principal: Principal) -> None:
    # As for cases: no case access for auditors yet (owner decision Q7).
    if principal.engagement is not None or Role.AUDITOR in principal.roles:
        raise ForbiddenError("auditor case access is not available yet")


def _may_read_draft(principal: Principal) -> bool:
    """Whether this person may read a draft: anyone who may request investigations."""
    return (
        isinstance(principal.identity, HumanIdentity)
        and Permission.INVESTIGATION_REQUEST in principal.permissions
    )


def _requested_by(principal: Principal, row: Investigation) -> bool:
    """Whether this person requested the current run."""
    person = principal.identity
    return isinstance(person, HumanIdentity) and (
        principal.tenant_id, person.tid, person.oid,
    ) == (row.tenant_id, row.requester_directory, row.requester_oid)  # fmt: skip


def _view(row: Investigation, *, replayed: bool = False) -> InvestigationView:
    return InvestigationView(row.case_id, row.state.value, row.run_no, row.reason_code, replayed)


class InvestigationService:
    """Request and read investigations, for analysts and compliance reviewers (D4)."""

    def __init__(
        self, identity: "IdentityService", gate: Gate, publish: Publish | None = None
    ) -> None:
        """Wire the ports.

        Args:
            identity (IdentityService): Authorizes and opens the transaction.
            gate (Gate): The startup gate; a request waits for an OPEN window.
            publish (Publish | None): Sends the selected event after commit; when None,
                the sweep publishes it.
        """
        self._identity = identity
        self._gate = gate
        self._publish = publish

    async def read(self, token: str, tenant: str | None, case_id: UUID) -> InvestigationView:
        """The case's investigation state, and its draft for anyone who may request one.

        The state follows the case's own visibility, with when the run was requested and
        whether by the reader. The draft needs more: a reader holding
        ``investigation.request``, the current run, and the case as the draft describes
        it. Any decision or rebuild since then withholds it.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.

        Returns:
            InvestigationView: The state, run number, safe reason code, and the draft or
            why it is withheld.

        Raises:
            NotFoundError: No such visible case in this tenant.
        """
        async with self._identity.authorize(token, tenant, Permission.CASE_READ) as request:
            _refuse_auditors(request.principal)
            rows = request.transaction.investigations()
            if await rows.case_priority(case_id) is None:
                raise NotFoundError("no such case in this tenant")
            found = await rows.by_case(case_id)
            if found is None:
                return InvestigationView(case_id, "NOT_REQUESTED", 0, None)
            view = replace(
                _view(found),
                requested_at=found.requested_at,
                requested_by_you=_requested_by(request.principal, found),
            )
            if found.state is not _V.DRAFTED:
                return view
            if not _may_read_draft(request.principal):
                return replace(view, content="permission_required")
            # Only this run's draft: an earlier run's stays published but is never shown.
            rid = run_id(found.tenant_id, found.id, found.run_no, found.attempt)
            draft = await rows.published_draft(found, rid)
        if draft is None:
            return view
        if not draft.current:
            return replace(view, content="out_of_date", current=False)
        return replace(view, content="available", current=True, draft=draft)

    async def request(
        self, token: str, tenant: str | None, case_id: UUID, key: UUID
    ) -> InvestigationView:
        """Queue an investigation of a visible case, once per idempotency key.

        Args:
            token (str): The bearer access token.
            tenant (str | None): The ``X-Tenant`` header.
            case_id (UUID): The case.
            key (UUID): The person's ``Idempotency-Key`` for this request.

        Returns:
            InvestigationView: The state after the request (``replayed`` for a retry).

        Raises:
            NotFoundError: No such visible case in this tenant.
            ForbiddenError: Not permitted, or an auditor.
            IdempotencyConflictError: The key already requested another case.
            VersionConflictError: An investigation of the case is queued or running.
        """
        try:
            await self._gate.check(Job.REPLAY)
        except WindowClosedError as exc:
            raise ServiceUnavailableError(str(exc)) from None
        async with self._identity.authorize(
            token, tenant, Permission.INVESTIGATION_REQUEST
        ) as request:
            principal = request.principal
            _refuse_auditors(principal)
            person = principal.identity
            if not isinstance(person, HumanIdentity):
                raise ForbiddenError("investigations are requested by people")
            rows = request.transaction.investigations()
            priority = await rows.case_priority(case_id)
            if priority is None:
                raise NotFoundError("no such case in this tenant")
            await rows.lock_slot(principal.tenant_id)
            earlier = await rows.by_key(person.tid, person.oid, key)
            if earlier is not None and earlier.case_id != case_id:
                raise IdempotencyConflictError("idempotency key reused")
            found = await rows.by_case(case_id)
            if earlier is not None and found is not None:
                # However late, a retry replays the case's current state: never a new run.
                return _view(found, replayed=True)
            if found is not None and found.state in ACTIVE:
                raise VersionConflictError("an investigation is already queued or running")
            pseudonym = principal.subject_pseudonym
            if found is None:
                queued = Investigation(
                    principal.tenant_id, uuid4(), case_id, _V.QUEUED, 1, 0, False, None, None,
                    person.tid, person.oid,
                )  # fmt: skip
                await rows.insert(queued, priority, pseudonym)
            else:
                INVESTIGATION.transition(found.state, _V.QUEUED, Actor.HUMAN)
                queued = Investigation(
                    found.tenant_id, found.id, case_id, _V.QUEUED, found.run_no + 1, 0, False,
                    None, None, person.tid, person.oid,
                )  # fmt: skip
                await rows.requeue(queued, priority, pseudonym)
            await rows.record_key(queued, key)  # committed with the request
            selected = await rows.select_next(principal.tenant_id)
            after = await rows.by_case(case_id)
            assert after is not None  # noqa: S101 - written above in this transaction
        if selected is not None and self._publish is not None:
            try:
                await self._publish(selected)
            except Exception as exc:
                # Committed: the request stands, and the sweep publishes what was missed.
                logger.warning("investigation.publish_failed: %s", type(exc).__name__)
        return _view(after)


# --- Handlers ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Stale:
    """The event no longer owns its investigation: nothing changes."""


@dataclass(frozen=True, slots=True)
class _Transient:
    """The ledger couldn't be reached, or the claim couldn't be made now."""


@dataclass(frozen=True, slots=True)
class _Outcome:
    """A run's recorded outcome, to write."""

    state: InvestigationState
    reason: str | None


STALE: Final = _Stale()
TRANSIENT: Final = _Transient()


INTERRUPTED: Final = _Outcome(_V.FAILED, "run_interrupted")


@dataclass(frozen=True, slots=True)
class PublishDraft:
    """A run closed ``DRAFTED``: apply publishes its candidate, or finds none (``Publish(rid)``)."""

    rid: UUID


def _outcome(outcome: str | None, reason: str | None) -> _Outcome:
    """The investigation's outcome for a run's recorded one (§6.5).

    Only this handler's own close records ``INCOMPLETE``. Anything else (failed,
    interrupted, closed by the reconciler, or missing) is ``FAILED(run_interrupted)``;
    the ledger keeps its own reason. ``DRAFTED`` is learned only through :class:`PublishDraft`.
    """
    if outcome == _V.INCOMPLETE.value:
        return _Outcome(_V.INCOMPLETE, reason or "agent_not_available")
    return INTERRUPTED


class InvestigationHandlers:
    """The two investigation handlers, sharing their database and ledger ports."""

    def __init__(
        self,
        rows_for: RowsFor,
        read_rows: ReadRows | None = None,
        open_runs: OpenRuns | None = None,
        publish: Publish | None = None,
        runner: AgentRunner | None = None,
        publisher: Publisher | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            rows_for (RowsFor): Investigation rows on a final transaction.
            read_rows (ReadRows | None): A short read transaction for ``prepare``; None
                where only the lock and terminal callbacks run (admin recovery).
            open_runs (OpenRuns | None): The ledger's runs; None without ledger
                settings, which makes every claim transient (and finally FAILED).
            publish (Publish | None): The post-commit fast path, if a queue is set.
            runner (AgentRunner | None): The agent for started runs; None closes them
                ``INCOMPLETE(agent_not_available)`` with nothing spent.
            publisher (Publisher | None): Publishes a ``DRAFTED`` run's candidate; without
                one a ``DRAFTED`` record ends ``FAILED(run_interrupted)``.
        """
        self._rows_for = rows_for
        self._read_rows = read_rows
        self._open_runs = open_runs
        self._publish = publish
        self._runner = runner
        self._publisher = publisher

    def handlers(self) -> dict[str, Handler]:
        """Both handlers, by event type.

        Returns:
            dict[str, Handler]: ``investigation_requested`` and ``investigation_run``.
        """
        return {
            REQUESTED: Handler(
                event_type=REQUESTED,
                permission=Permission.INVESTIGATION_REQUEST,
                services=frozenset(),
                prepare=self._prepare_requested,
                apply=self._apply_requested,
                on_refused=self._refused(_V.QUEUED),
                lock_rows=self._lock_rows,
                on_terminal=self._terminal(_V.QUEUED),
                after_commit=self._after_commit,
            ),
            RUN: Handler(
                event_type=RUN,
                permission=Permission.INVESTIGATION_REQUEST,
                services=frozenset(),
                prepare=self._prepare_run,
                apply=self._apply_run,
                on_refused=self._refused(_V.RUNNING),
                lock_rows=self._lock_rows,
                on_terminal=self._terminal(_V.RUNNING),
                after_commit=self._after_commit,
            ),
        }

    async def _read(self, task: Task) -> Investigation | None:
        if task.subject_id is None or self._read_rows is None:
            return None
        async with self._read_rows(task.envelope.tenant_id) as rows:
            return await rows.lock(task.envelope.tenant_id, task.subject_id)

    async def _lock_rows(self, task: Task, scope: EffectScope) -> None:
        rows = self._rows_for(scope)
        await rows.lock_slot(task.envelope.tenant_id)
        if task.subject_id is not None:
            await rows.lock(task.envelope.tenant_id, task.subject_id)

    async def _locked(
        self, task: Task, scope: EffectScope
    ) -> tuple[InvestigationRows, Investigation | None]:
        rows = self._rows_for(scope)
        if task.subject_id is None:
            return rows, None
        return rows, await rows.lock(task.envelope.tenant_id, task.subject_id)

    async def _after_commit(self, task: Task, applied: object) -> None:
        if isinstance(applied, Envelope) and self._publish is not None:
            await self._publish(applied)

    # investigation_requested

    async def _prepare_requested(self, task: Task, lease: Lease) -> object:
        row = await self._read(task)
        if row is None or not owns(row, task, _V.QUEUED):
            return STALE
        if self._open_runs is None:
            return TRANSIENT
        try:
            async with self._open_runs() as runs:
                return await runs.claim(
                    task.envelope.tenant_id, row.id, row.run_no, row.attempt,
                    task.envelope.outbox_id, lease.gen,
                )  # fmt: skip
        except (LedgerUnavailableError, ClaimUnavailableError, Refused):
            return TRANSIENT

    async def _apply_requested(self, task: Task, prepared: object, scope: EffectScope) -> object:
        rows, row = await self._locked(task, scope)
        if row is None or isinstance(prepared, _Stale) or not owns(row, task, _V.QUEUED):
            return None
        if isinstance(prepared, Claimed):
            INVESTIGATION.transition(row.state, _V.RUNNING, Actor.SYSTEM)
            run_event = await rows.task(RUN, row)
            await rows.own(row, _V.RUNNING, run_event.outbox_id)  # ownership moves here
            return run_event
        if isinstance(prepared, Deferred):
            state = _V.DEFERRED_DISABLED if prepared.reason == "disabled" else _V.DEFERRED_BUDGET
            return await finish(rows, row, state, prepared.reason)
        if row.attempt < MAX_RETRIES:
            retry = replace(row, attempt=row.attempt + 1)
            event = await rows.task(REQUESTED, retry)
            await rows.own(retry, _V.QUEUED, event.outbox_id)
            return None  # no fast path: the sweep sends it once it is 11 minutes old
        return await finish(rows, row, _V.FAILED, "ledger_unavailable")

    # investigation_run

    async def _prepare_run(self, task: Task, lease: Lease) -> object:
        row = await self._read(task)
        if row is None or not owns(row, task, _V.RUNNING):
            return STALE
        if self._open_runs is None:
            # Ledger settings gone after the claim: end it visibly rather than retry for
            # ever; the reconciler still finishes the run once the ledger is back.
            return _Outcome(_V.FAILED, "ledger_unavailable")
        rid = run_id(task.envelope.tenant_id, row.id, row.run_no, row.attempt)
        try:
            async with self._open_runs() as runs:
                return await self._run(runs, rid, task, lease, RunRequest.of(row))
        except LedgerUnavailableError as exc:
            # Claimed, and the ledger (or the close) can't be reached now: a counted
            # failure, so a lasting outage ends DEAD, which frees the slot. The run keeps
            # its liability and recorded outcome for the next delivery or the reconciler.
            raise HandlerFailedError("ledger unavailable after the claim") from exc

    async def _run(
        self, runs: Runs, rid: UUID, task: Task, lease: Lease, request: RunRequest
    ) -> object:
        tenant, outbox_id = task.envelope.tenant_id, task.envelope.outbox_id
        try:
            taken = await runs.take_over(rid, tenant, outbox_id, lease.gen)
        except Refused as refused:
            # The database says this event still owns the run, the ledger refuses it (an
            # expired claim the reconciler is closing, another tenant or binding, or a
            # newer lease there). Neither proves anything alone, so touch nothing: a
            # counted failure under this event's fence. The reconciler finishes its own
            # close and the next delivery replays CLOSED; anything that never resolves
            # ends DEAD, which frees the slot. A lost fence leaves the successor alone.
            raise HandlerFailedError(f"takeover refused: {refused.reason}") from None
        if taken.kind is TakeoverKind.CLOSED:
            return self._recorded(rid, taken.outcome, taken.reason)  # replay, never the agent
        if taken.kind is TakeoverKind.MISSING:
            return INTERRUPTED
        unverified = False
        if taken.kind is TakeoverKind.STARTED and self._runner is not None:
            result = await self._runner.run(task, rid, lease, taken, request, runs)
            outcome, reason, unverified = result.outcome, result.reason, result.stop_unverified
        elif taken.kind is TakeoverKind.STARTED:
            # No agent composed: close with nothing spent, so the whole encumbrance returns.
            outcome, reason = _V.INCOMPLETE.value, "agent_not_available"
        else:
            # Interrupted or closing: finish the close; the first recorded outcome wins.
            outcome, reason = _V.FAILED.value, "run_interrupted"
        # An unverified stop gets exactly one close: no renewal or retry extends its run.
        retries = 0 if unverified else CLOSE_RETRIES
        closed = await self._close(runs, rid, outcome, reason, task, lease, taken, retries)
        if not closed.done:
            raise LedgerUnavailableError("sent work still open")
        if unverified:
            # Closed once, but the month may still be enabled: never an ordinary outcome.
            raise HandlerFailedError("mismatch stop unverified")
        return self._recorded(rid, closed.outcome, closed.reason)

    @staticmethod
    async def _close(
        runs: Runs, rid: UUID, outcome: str, reason: str | None, task: Task, lease: Lease,
        taken: Takeover, retries: int,
    ) -> Closed:  # fmt: skip
        """Close, retrying a transient storage failure of the close itself (design §8.6).

        At most ``retries`` more attempts, each after a successful same-lease renewal
        and only before the run's original cleanup deadline. A refusal (lost binding) and
        a lost lease propagate; a close still waiting on sent work is not retried here.
        """
        deadline = taken.cleanup_deadline
        for attempt in range(retries + 1):
            try:
                return await runs.close(
                    rid, outcome, reason, outbox_id=task.envelope.outbox_id, lease_gen=lease.gen
                )
            except LedgerUnavailableError:
                if attempt == retries or deadline is None or runs.now() >= deadline:
                    raise
                await lease.renew()  # LeaseLostError ends it: another delivery owns the run
                if runs.now() >= deadline:
                    raise  # the renewal used up the time: no close begins at the deadline
        raise AssertionError("unreachable")

    @staticmethod
    def _recorded(rid: UUID, outcome: str | None, reason: str | None) -> object:
        if outcome == _V.DRAFTED.value:
            return PublishDraft(rid)
        return _outcome(outcome, reason)

    async def _apply_run(self, task: Task, prepared: object, scope: EffectScope) -> object:
        rows, row = await self._locked(task, scope)
        if row is None or not owns(row, task, _V.RUNNING):
            return None
        if isinstance(prepared, PublishDraft):
            same = run_id(row.tenant_id, row.id, row.run_no, row.attempt) == prepared.rid
            if not same or self._publisher is None:
                return await finish(rows, row, INTERRUPTED.state, INTERRUPTED.reason)
            state, reason = await self._publisher.publish(scope, row, prepared.rid)
            return await finish(rows, row, state, reason)
        if not isinstance(prepared, _Outcome):
            return None
        return await finish(rows, row, prepared.state, prepared.reason)

    # refusal and dead tasks: database only, published by the sweep

    def _refused(
        self, state: InvestigationState
    ) -> Callable[[Task, str, EffectScope], Awaitable[None]]:
        async def on_refused(task: Task, refusal: str, scope: EffectScope) -> None:
            # Revoked or no longer permitted alike, the requester's authority is gone
            # (§6.7); the outbox row keeps the distinct refusal for its audit.
            rows, row = await self._locked(task, scope)
            if row is not None and owns(row, task, state):
                await finish(rows, row, _V.FAILED, "actor_revoked")

        return on_refused

    def _terminal(
        self, state: InvestigationState
    ) -> Callable[[Task, EffectScope], Awaitable[None]]:
        async def on_terminal(task: Task, scope: EffectScope) -> None:
            rows, row = await self._locked(task, scope)
            if row is not None and owns(row, task, state):
                await finish(rows, row, _V.FAILED, "task_dead")

        return on_terminal
