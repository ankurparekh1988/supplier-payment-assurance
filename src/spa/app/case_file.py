"""The case file's fenced steps: a run's binding at its start, then its draft or its outcome.

Each step runs through :meth:`spa.app.tasks.Lease.fenced_step`, so it holds the
requester's memberships, the tenant slot, the investigation and the outbox row, in the
consumer's order. It first proves the event still owns the running attempt. The
candidate step then takes the case locks and compares the head with the binding the start
step persisted, version included, so a draft is never written over a changed case. A run
that ends without a draft records its outcome, code and validator codes instead, once.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from spa.app.investigations import Investigation, RowsFor, owns
from spa.app.tasks import EffectScope, HandlerFailedError, Task
from spa.domain.ledger import run_id
from spa.domain.states import InvestigationState


@dataclass(frozen=True, slots=True)
class RunRecord:
    """The binding a run persists at its start step: ``agent_run``'s immutable columns.

    Attributes:
        tenant_id (UUID): The tenant.
        investigation_id (UUID): The investigation.
        run_no (int): Its run number.
        attempt (int): Its attempt.
        run_id (UUID): The ledger run id.
        case_id (UUID): The case.
        revision_no (int): The head revision bound.
        requester_directory (UUID): The requester's directory.
        requester_oid (UUID): The requester's object id.
        case_status (str): The case status bound.
        case_version (int): The case header's version bound.
        build_id (UUID): The current build bound.
        build_generation (int): Its generation.
        ledger_generation (int): The ledger run's generation at takeover.
        approval_digest (str): The approval this run consumes, once per tenant.
        prompt_version (str): The prompt the run uses.
        deployment (str): The model deployment it calls.
        restricted_class (str): The case's class.
    """

    tenant_id: UUID
    investigation_id: UUID
    run_no: int
    attempt: int
    run_id: UUID
    case_id: UUID
    revision_no: int
    requester_directory: UUID
    requester_oid: UUID
    case_status: str
    case_version: int
    build_id: UUID
    build_generation: int
    ledger_generation: int
    approval_digest: str
    prompt_version: str
    deployment: str
    restricted_class: str


@dataclass(frozen=True, slots=True)
class PersistedRun:
    """A persisted binding as the worker reads it back: what later checks compare.

    Attributes:
        tenant_id (UUID): The tenant.
        investigation_id (UUID): The investigation.
        run_no (int): Its run number.
        attempt (int): Its attempt.
        run_id (UUID): The ledger run id.
        case_id (UUID): The case.
        revision_no (int): The head revision bound.
        requester_directory (UUID): The requester's directory.
        requester_oid (UUID): The requester's object id.
        case_status (str): The case status bound.
        case_version (int): The case header's version bound, never refreshed.
        build_id (UUID): The current build bound.
        build_generation (int): Its generation.
        approval_digest (str): The approval the run consumed.
        restricted_class (str): The case's class.
    """

    tenant_id: UUID
    investigation_id: UUID
    run_no: int
    attempt: int
    run_id: UUID
    case_id: UUID
    revision_no: int
    requester_directory: UUID
    requester_oid: UUID
    case_status: str
    case_version: int
    build_id: UUID
    build_generation: int
    approval_digest: str
    restricted_class: str


@dataclass(frozen=True, slots=True)
class RunUsage:
    """What a run used, as its own calls reported it (the ledger holds the money truth).

    Attributes:
        model (str | None): The model the response named, if any call returned.
        model_calls (int): Model calls the spend gate confirmed as sent.
        tool_calls (int): Tool calls made.
        prompt_tokens (int | None): Input tokens reported.
        completion_tokens (int | None): Output tokens reported.
        reasoning_tokens (int | None): Reasoning tokens within the output, if reported.
        reserved_micro (int | None): Micro-USD reserved.
        settled_micro (int | None): Micro-USD settled.
        latency_ms (int | None): Model latency.
        model_attempts (int): Model calls attempted, sent or not: what the run's limit
            counts. Not stored; ``model_calls`` is.
    """

    model: str | None
    model_calls: int
    tool_calls: int
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    reserved_micro: int | None
    settled_micro: int | None
    latency_ms: int | None
    model_attempts: int = 0


@dataclass(frozen=True, slots=True)
class Registration:
    """One released evidence row, kept with the run (text as digests only).

    Attributes:
        evidence_id (str): ``ev1:`` and the row's digest.
        kind (str): ``case``, ``member`` or ``flag``.
        request_nos (tuple[int, ...]): The tool requests that released it.
        source_binding (Mapping[str, Any]): Where it was read.
        fields (Mapping[str, Any]): Its typed fields.
        text_digests (Mapping[str, Any]): Its text fields' digests.
        provenance (str): Its provenance class.
    """

    evidence_id: str
    kind: str
    request_nos: tuple[int, ...]
    source_binding: Mapping[str, Any]
    fields: Mapping[str, Any]
    text_digests: Mapping[str, Any]
    provenance: str


@dataclass(frozen=True, slots=True)
class Candidate:
    """A validated, server-rendered draft, written ``PENDING`` until publication.

    Attributes:
        assessment (str): The draft's assessment.
        claims (Sequence[Any]): Rendered claims.
        reasoning (Sequence[Any]): Rendered reasoning.
        missing (Sequence[Any]): What is missing.
        next_steps (Sequence[Any]): Next steps.
        limitations (Sequence[Any]): Limitations.
        model (str): The model that produced it.
        prompt_version (str): The prompt it answered.
        generated_at (datetime): When it was generated.
        draft (Mapping[str, Any]): The ``draft/2`` JSON (refs only; private).
        manifest (Mapping[str, Any]): The evidence manifest (text as digests; private).
        candidate_digest (str): The candidate's digest.
        registrations (tuple[Registration, ...]): The evidence it cites.
    """

    assessment: str
    claims: Sequence[Any]
    reasoning: Sequence[Any]
    missing: Sequence[Any]
    next_steps: Sequence[Any]
    limitations: Sequence[Any]
    model: str
    prompt_version: str
    generated_at: datetime
    draft: Mapping[str, Any]
    manifest: Mapping[str, Any]
    candidate_digest: str
    registrations: tuple[Registration, ...]


class StepOutcome(StrEnum):
    """What a fenced step did."""

    STARTED = "started"
    DRAFTED = "drafted"
    CASE_CHANGED = "case_changed"
    NOT_OWNED = "run_not_owned"
    APPROVAL_USED = "agent_not_available"
    """The approval already started a run: refused as no agent is available for it."""
    INCOMPLETE = "incomplete"
    """The runner closed the run without a draft (its code says why)."""
    FAILED = "failed"
    """The runner failed the run (its requester's authority went)."""


class CaseFileRows(Protocol):
    """The case file's rows on a fenced step's transaction. Implemented in ``spa.db``.

    A permission failure raises :class:`spa.app.tasks.HandlerFailedError`, so it counts
    towards DEAD and is never retried uncounted.
    """

    async def insert_run(self, record: RunRecord) -> bool:
        """Insert the binding; False if its approval already started a run."""

    async def run(self, tenant_id: UUID, rid: UUID) -> PersistedRun | None:
        """The persisted binding, or None."""

    async def lock_case_shared(self, tenant_id: UUID, case_id: UUID) -> bool:
        """Take the tenant's shared case lock, then the case row ``FOR SHARE``."""

    async def head_matches(self, record: PersistedRun) -> bool:
        """Whether the case head is still exactly the binding's, version included."""

    async def insert_candidate(self, record: PersistedRun, candidate: Candidate) -> None:
        """Insert the registrations and the ``PENDING`` draft."""

    async def record_outcome(
        self,
        tenant_id: UUID,
        rid: UUID,
        outcome: StepOutcome,
        usage: RunUsage | None,
        *,
        code: str | None = None,
        failure_codes: tuple[str, ...] = (),
    ) -> None:
        """Write the runner's outcome, its code and the validator's codes, once."""

    async def draft_status(self, tenant_id: UUID, rid: UUID) -> str | None:
        """The run's draft status, or None when no draft was written."""

    async def publish(self, tenant_id: UUID, rid: UUID) -> bool:
        """Publish the run's ``PENDING`` candidate; False if there was none."""


FilesFor = Callable[[EffectScope], CaseFileRows]
"""Case-file rows on a fenced step's transaction."""


class CaseFileSteps:
    """The start and candidate steps, run through ``Lease.fenced_step``."""

    def __init__(self, rows_for: RowsFor, files_for: FilesFor) -> None:
        """Wire the ports.

        Args:
            rows_for (RowsFor): Investigation rows on the step's transaction.
            files_for (FilesFor): Case-file rows on the step's transaction.
        """
        self._rows_for = rows_for
        self._files_for = files_for

    async def _owned(self, task: Task, scope: EffectScope, rid: UUID) -> bool:
        if task.subject_id is None:
            return False
        rows = self._rows_for(scope)
        row = await rows.lock(task.envelope.tenant_id, task.subject_id)  # locked already
        return (
            row is not None
            and owns(row, task, InvestigationState.RUNNING)
            and run_id(row.tenant_id, row.id, row.run_no, row.attempt) == rid
        )

    async def start(self, task: Task, scope: EffectScope, record: RunRecord) -> StepOutcome:
        """Persist the binding, consuming its approval under the slot lock.

        Args:
            task (Task): The run event.
            scope (EffectScope): The fenced step's transaction.
            record (RunRecord): The binding.

        Returns:
            StepOutcome: ``STARTED``, ``APPROVAL_USED`` or ``NOT_OWNED``.
        """
        if not await self._owned(task, scope, record.run_id):
            return StepOutcome.NOT_OWNED
        if not await self._files_for(scope).insert_run(record):
            return StepOutcome.APPROVAL_USED
        return StepOutcome.STARTED

    async def candidate(
        self, task: Task, scope: EffectScope, rid: UUID, candidate: Candidate, usage: RunUsage
    ) -> StepOutcome:
        """Write the candidate if the case is still as bound; otherwise record the change.

        Args:
            task (Task): The run event.
            scope (EffectScope): The fenced step's transaction.
            rid (UUID): The run.
            candidate (Candidate): The validated draft.
            usage (RunUsage): What the run used.

        Returns:
            StepOutcome: ``DRAFTED``, ``CASE_CHANGED`` or ``NOT_OWNED``.
        """
        if not await self._owned(task, scope, rid):
            return StepOutcome.NOT_OWNED
        files = self._files_for(scope)
        record = await files.run(task.envelope.tenant_id, rid)
        if record is None:
            return StepOutcome.NOT_OWNED
        current = await files.lock_case_shared(
            record.tenant_id, record.case_id
        ) and await files.head_matches(record)
        if not current:
            await files.record_outcome(record.tenant_id, rid, StepOutcome.CASE_CHANGED, usage)
            return StepOutcome.CASE_CHANGED
        await files.insert_candidate(record, candidate)
        await files.record_outcome(record.tenant_id, rid, StepOutcome.DRAFTED, usage)
        return StepOutcome.DRAFTED

    async def close(
        self,
        task: Task,
        scope: EffectScope,
        rid: UUID,
        state: InvestigationState,
        code: str,
        usage: RunUsage,
        failure_codes: tuple[str, ...] = (),
    ) -> StepOutcome:
        """Record a run that ended without a draft: its state, code and validator codes.

        No case lock is taken: nothing is written that a reader shows. The write is
        once only, so a second record for the run is a counted failure.

        Args:
            task (Task): The run event.
            scope (EffectScope): The fenced step's transaction.
            rid (UUID): The run.
            state (InvestigationState): ``INCOMPLETE`` or ``FAILED``.
            code (str): The closing code.
            usage (RunUsage): What the run used.
            failure_codes (tuple[str, ...]): The validator's codes, if it refused the draft.

        Returns:
            StepOutcome: ``INCOMPLETE``, ``FAILED`` or ``NOT_OWNED``.

        Raises:
            ValueError: For any other state.
        """
        if state not in (InvestigationState.INCOMPLETE, InvestigationState.FAILED):
            raise ValueError("only a run that ended without a draft is closed here")
        if not await self._owned(task, scope, rid):
            return StepOutcome.NOT_OWNED
        files = self._files_for(scope)
        record = await files.run(task.envelope.tenant_id, rid)
        if record is None:
            return StepOutcome.NOT_OWNED
        outcome = StepOutcome(state.value.lower())
        await files.record_outcome(
            record.tenant_id, rid, outcome, usage, code=code, failure_codes=failure_codes
        )
        return outcome

    async def publish(
        self, scope: EffectScope, row: Investigation, rid: UUID
    ) -> tuple[InvestigationState, str | None]:
        """Publish a ``DRAFTED`` run's candidate inside apply, under the case locks.

        Replay never refreshes the binding: the head is compared with the persisted one,
        its original case version included. A missing or foreign candidate is never
        manufactured.

        Args:
            scope (EffectScope): Apply's transaction (slot, investigation and outbox locked).
            row (Investigation): The locked, owned investigation.
            rid (UUID): The run, derived from that row.

        Returns:
            tuple[InvestigationState, str | None]: ``DRAFTED``, ``INCOMPLETE(case_changed)``
            or ``FAILED(run_interrupted)`` for a missing or foreign binding, or no candidate.

        Raises:
            HandlerFailedError: For an already published candidate, or a publication that
                updates no row: an integrity failure, counted.
        """
        files = self._files_for(scope)
        record = await files.run(row.tenant_id, rid)
        expected = (row.id, row.case_id, row.requester_directory, row.requester_oid)
        if record is None or (
            record.investigation_id, record.case_id, record.requester_directory,
            record.requester_oid,
        ) != expected:  # fmt: skip
            return InvestigationState.FAILED, "run_interrupted"
        current = await files.lock_case_shared(
            record.tenant_id, record.case_id
        ) and await files.head_matches(record)
        if not current:
            return InvestigationState.INCOMPLETE, "case_changed"  # the candidate stays private
        status = await files.draft_status(record.tenant_id, rid)
        if status is None:
            return InvestigationState.FAILED, "run_interrupted"  # missing evidence
        if status != "PENDING" or not await files.publish(record.tenant_id, rid):
            raise HandlerFailedError("publication found no pending candidate")
        return InvestigationState.DRAFTED, None
