"""The case file's rows (migration 0015) on a fenced step's worker transaction.

The worker writes them under its own column grants. A permission failure is a counted
failure (:class:`spa.app.tasks.HandlerFailedError`), never an uncounted retry, so a grant
that goes missing ends the task DEAD, which frees the slot.
"""

import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.case_file import Candidate, PersistedRun, RunRecord, RunUsage, StepOutcome
from spa.app.tasks import EffectScope, HandlerFailedError
from spa.db.agent_sql import HEAD
from spa.db.cases import lock_case_shared

__all__ = ["PostgresCaseFiles", "lock_case_shared"]

_RUN_COLUMNS = (
    "tenant_id, investigation_id, run_no, attempt, run_id, case_id, revision_no, "
    "requester_directory, requester_oid, case_status, case_version, build_id, "
    "build_generation, ledger_generation, approval_digest, prompt_version, deployment, "
    "restricted_class"
)
_READ_COLUMNS = (
    "tenant_id, investigation_id, run_no, attempt, run_id, case_id, revision_no, "
    "requester_directory, requester_oid, case_status, case_version, build_id, "
    "build_generation, approval_digest, restricted_class"
)
"""The binding columns the worker may read back: exactly its grant."""
_INSERT_RUN = text(
    f"INSERT INTO spa.agent_run ({_RUN_COLUMNS}) VALUES ("  # noqa: S608
    + ", ".join(f":{c.strip()}" for c in _RUN_COLUMNS.split(","))
    + ") ON CONFLICT (tenant_id, approval_digest) DO NOTHING RETURNING run_id"
)
_RUN = text(
    f"SELECT {_READ_COLUMNS} FROM spa.agent_run "  # noqa: S608
    "WHERE tenant_id = :t AND run_id = :r"
)
_HEAD = text(HEAD)
_INSERT_EVIDENCE = text(
    "INSERT INTO spa.evidence_registration (tenant_id, run_id, evidence_id, investigation_id, "
    "case_id, revision_no, kind, request_nos, source_binding, fields, text_digests, provenance, "
    "restricted_class) VALUES (:tenant_id, :run_id, :evidence_id, :investigation_id, :case_id, "
    ":revision_no, :kind, CAST(:request_nos AS smallint[]), CAST(:source_binding AS jsonb), "
    "CAST(:fields AS jsonb), CAST(:text_digests AS jsonb), :provenance, :restricted_class)"
)
_INSERT_DRAFT = text(
    "INSERT INTO spa.case_file_draft (tenant_id, run_id, investigation_id, case_id, "
    "revision_no, status, requester_directory, requester_oid, assessment, claims, reasoning, "
    "missing, next_steps, limitations, model, prompt_version, generated_at, build_id, "
    "case_version, draft, manifest, candidate_digest, restricted_class) VALUES (:tenant_id, "
    ":run_id, :investigation_id, :case_id, :revision_no, 'PENDING', :requester_directory, "
    ":requester_oid, :assessment, CAST(:claims AS jsonb), CAST(:reasoning AS jsonb), "
    "CAST(:missing AS jsonb), CAST(:next_steps AS jsonb), CAST(:limitations AS jsonb), :model, "
    ":prompt_version, :generated_at, :build_id, :case_version, CAST(:draft AS jsonb), "
    "CAST(:manifest AS jsonb), :candidate_digest, :restricted_class)"
)
_OUTCOME = text(
    "UPDATE spa.agent_run SET runner_outcome = :outcome, outcome_code = :code, "
    "failure_codes = CAST(:failure_codes AS text[]), model = :model, "
    "model_calls = :model_calls, tool_calls = :tool_calls, prompt_tokens = :prompt_tokens, "
    "completion_tokens = :completion_tokens, reasoning_tokens = :reasoning_tokens, "
    "reserved_micro = :reserved_micro, settled_micro = :settled_micro, "
    "latency_ms = :latency_ms, generated_at = clock_timestamp() "
    "WHERE tenant_id = :t AND run_id = :r AND runner_outcome IS NULL"
)

_DRAFT_STATUS = text("SELECT status FROM spa.case_file_draft WHERE tenant_id = :t AND run_id = :r")
_PUBLISH = text(
    "UPDATE spa.case_file_draft SET status = 'PUBLISHED', published_at = clock_timestamp() "
    "WHERE tenant_id = :t AND run_id = :r AND status = 'PENDING'"
)


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


class PostgresCaseFiles:
    """The case-file rows on one worker transaction's connection."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Keep the connection.

        Args:
            connection (AsyncConnection): The fenced step's transaction.
        """
        self._connection = connection

    @classmethod
    def of(cls, scope: EffectScope) -> "PostgresCaseFiles":
        """The rows on a worker transaction's connection.

        Args:
            scope (EffectScope): A transaction exposing ``connection``.

        Returns:
            PostgresCaseFiles: Rows on that connection.

        Raises:
            TypeError: If the scope has no database connection.
        """
        connection = getattr(scope, "connection", None)
        if not isinstance(connection, AsyncConnection):
            raise TypeError("case-file rows need a database transaction")
        return cls(connection)

    async def _run(self, statement: Any, params: Mapping[str, Any]) -> Any:
        try:
            return await self._connection.execute(statement, dict(params))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "42501":
                raise HandlerFailedError("case-file permission refused") from exc
            raise

    async def insert_run(self, record: RunRecord) -> bool:
        """Insert the binding; False if its approval already started a run.

        Args:
            record (RunRecord): The binding.

        Returns:
            bool: Whether this call inserted it.
        """
        values = {c.strip(): getattr(record, c.strip()) for c in _RUN_COLUMNS.split(",")}
        return (await self._run(_INSERT_RUN, values)).first() is not None

    async def run(self, tenant_id: UUID, rid: UUID) -> PersistedRun | None:
        """The persisted binding, or None.

        Args:
            tenant_id (UUID): The tenant.
            rid (UUID): The run.

        Returns:
            PersistedRun | None: The binding, or None.
        """
        row = (await self._run(_RUN, {"t": tenant_id, "r": rid})).first()
        return None if row is None else PersistedRun(**row._mapping)

    async def lock_case_shared(self, tenant_id: UUID, case_id: UUID) -> bool:
        """Take the tenant's shared case lock, then the case row ``FOR SHARE``.

        Args:
            tenant_id (UUID): The tenant.
            case_id (UUID): The case.

        Returns:
            bool: Whether the case is visible.
        """
        try:
            return await lock_case_shared(self._connection, tenant_id, case_id)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "42501":
                raise HandlerFailedError("case lock permission refused") from exc
            raise

    async def head_matches(self, record: PersistedRun) -> bool:
        """Whether the case head is still exactly the binding's, version included.

        Args:
            record (RunRecord): The persisted binding.

        Returns:
            bool: True only if status, version, revision, class and the current build
            all equal the binding's and the head is current.
        """
        head = (
            await self._run(_HEAD, {"tenant": record.tenant_id, "case_id": record.case_id})
        ).first()
        if head is None or not head.current:
            return False
        return (
            head.status, head.version, head.revision_no, head.restricted_class, head.build_id,
            head.build_generation,
        ) == (
            record.case_status, record.case_version, record.revision_no,
            record.restricted_class, record.build_id, record.build_generation,
        )  # fmt: skip

    async def insert_candidate(self, record: PersistedRun, candidate: Candidate) -> None:
        """Insert the registrations and the ``PENDING`` draft.

        Args:
            record (RunRecord): The persisted binding.
            candidate (Candidate): The validated draft.
        """
        key = {
            "tenant_id": record.tenant_id, "run_id": record.run_id,
            "investigation_id": record.investigation_id, "case_id": record.case_id,
            "revision_no": record.revision_no, "restricted_class": record.restricted_class,
        }  # fmt: skip
        for reg in candidate.registrations:
            await self._run(
                _INSERT_EVIDENCE,
                {
                    **key,
                    "evidence_id": reg.evidence_id,
                    "kind": reg.kind,
                    "request_nos": list(reg.request_nos),
                    "source_binding": _json(reg.source_binding),
                    "fields": _json(reg.fields),
                    "text_digests": _json(reg.text_digests),
                    "provenance": reg.provenance,
                },
            )
        await self._run(
            _INSERT_DRAFT,
            {
                **key,
                "requester_directory": record.requester_directory,
                "requester_oid": record.requester_oid,
                "assessment": candidate.assessment,
                "claims": _json(candidate.claims),
                "reasoning": _json(candidate.reasoning),
                "missing": _json(candidate.missing),
                "next_steps": _json(candidate.next_steps),
                "limitations": _json(candidate.limitations),
                "model": candidate.model,
                "prompt_version": candidate.prompt_version,
                "generated_at": candidate.generated_at,
                "build_id": record.build_id,
                "case_version": record.case_version,
                "draft": _json(candidate.draft),
                "manifest": _json(candidate.manifest),
                "candidate_digest": candidate.candidate_digest,
            },
        )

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
        """Write the runner's outcome, its code and the validator's codes, once.

        Args:
            tenant_id (UUID): The tenant.
            rid (UUID): The run.
            outcome (StepOutcome): ``DRAFTED``, ``CASE_CHANGED``, ``INCOMPLETE`` or
                ``FAILED``.
            usage (RunUsage | None): What the run used, if known.
            code (str | None): The closing code; ``case_changed`` names its own, and
                ``DRAFTED`` has none.
            failure_codes (tuple[str, ...]): The validator's codes, if it refused the draft.

        Raises:
            HandlerFailedError: If no unrecorded binding exists for the run.
        """
        spent = usage or RunUsage(None, 0, 0, None, None, None, None, None, None)
        if outcome is StepOutcome.DRAFTED:
            code = None
        elif outcome is StepOutcome.CASE_CHANGED:
            code = outcome.value
        params = {
            "t": tenant_id, "r": rid, "outcome": outcome.value, "code": code,
            "failure_codes": list(failure_codes) or None,
            "model": spent.model, "model_calls": spent.model_calls,
            "tool_calls": spent.tool_calls, "prompt_tokens": spent.prompt_tokens,
            "completion_tokens": spent.completion_tokens,
            "reasoning_tokens": spent.reasoning_tokens,
            "reserved_micro": spent.reserved_micro, "settled_micro": spent.settled_micro,
            "latency_ms": spent.latency_ms,
        }  # fmt: skip
        if (await self._run(_OUTCOME, params)).rowcount != 1:
            raise HandlerFailedError("the run's outcome is missing or already recorded")

    async def draft_status(self, tenant_id: UUID, rid: UUID) -> str | None:
        """The run's draft status.

        Args:
            tenant_id (UUID): The tenant.
            rid (UUID): The run.

        Returns:
            str | None: ``PENDING`` or ``PUBLISHED``; None when no draft was written.
        """
        row = (await self._run(_DRAFT_STATUS, {"t": tenant_id, "r": rid})).first()
        return None if row is None else str(row.status)

    async def publish(self, tenant_id: UUID, rid: UUID) -> bool:
        """Publish the run's ``PENDING`` candidate.

        Args:
            tenant_id (UUID): The tenant.
            rid (UUID): The run.

        Returns:
            bool: Whether exactly one candidate was published.
        """
        return bool((await self._run(_PUBLISH, {"t": tenant_id, "r": rid})).rowcount == 1)
