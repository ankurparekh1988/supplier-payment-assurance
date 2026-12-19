"""Admin recovery of outbox work: replay a dead task, or fail a stuck one.

Both need ``outbox.recover`` (admin, sensitive): the membership is locked and a fresh
sign-in checked in the same transaction as the change. Each is a compare-and-set on
what the admin saw (the replay generation; for fail also the failure count and the
lease generation), so a retried or stale request can't count twice or act on newer
work; a row in another tenant reads as not found. A replay's wake-up
is sent only after the transaction commits.
"""

import re
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from spa.app.authz import HumanIdentity, Permission
from spa.app.dispatch import FastPath
from spa.app.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    ServiceUnavailableError,
)
from spa.app.identity import IdentityService
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.app.tasks import Handler, Task, terminal_hooks
from spa.domain.envelope import Envelope

_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True, slots=True)
class Recovered:
    """The row after a recovery action.

    Attributes:
        envelope (Envelope): Its identity and (new) generation.
        before (str): Status before.
        after (str): Status after.
        failure_count (int): Recorded failures after.
        lease_gen (int): The lease generation after; a later fail must quote it.
    """

    envelope: Envelope
    before: str
    after: str
    failure_count: int
    lease_gen: int


class OutboxMissingError(Exception):
    """No such row in the selected tenant."""


class OutboxMovedError(Exception):
    """The row exists but isn't in the expected state or generation."""


class RecoveryTransaction(Protocol):
    """Recovery operations in the admin's authorized transaction."""

    async def replay(
        self, outbox_id: UUID, expected_replay_count: int, by: HumanIdentity
    ) -> Recovered:
        """DEAD or POISONED → PENDING as a new generation.

        Raises:
            OutboxMissingError: No such row here.
            OutboxMovedError: Not replayable at that generation.
        """

    async def peek(self, outbox_id: UUID) -> Task | None:
        """The row's immutable fields (no lock, no actor), or None if not found."""

    async def fail(
        self,
        outbox_id: UUID,
        expected_replay_count: int,
        expected_failure_count: int,
        expected_lease_gen: int,
    ) -> Recovered:
        """Record one failure on a stuck row; at the limit, DEAD plus an obligation.

        Raises:
            OutboxMissingError: No such row here.
            OutboxMovedError: Not at those counts and lease generation, leased,
                finished or processed.
        """

    async def audit(
        self,
        tenant_id: UUID,
        actor_pseudonym: str,
        action: str,
        outbox_id: UUID,
        reason: str,
        before: str,
        after: str,
    ) -> None:
        """Append the admin's action to the audit log."""


class RecoveryService:
    """Replay and fail, for administrators."""

    def __init__(
        self,
        identity: IdentityService,
        gate: Gate,
        fast_path: FastPath | None = None,
        handlers: Mapping[str, Handler] | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            identity (IdentityService): Authorizes the admin and opens the transaction.
            gate (Gate): The startup gate; recovery waits for an OPEN window.
            fast_path (FastPath | None): Sends a replay's wake-up after commit; when
                None, the sweep publishes it.
            handlers (Mapping[str, Handler] | None): The worker's handlers, for their
                ``on_terminal`` when a failure makes a task DEAD.
        """
        self._identity = identity
        self._gate = gate
        self._fast_path = fast_path
        self._handlers = handlers or {}

    async def replay(
        self,
        token: str,
        tenant_header: str | None,
        outbox_id: UUID,
        expected_replay_count: int,
        reason: str,
    ) -> Recovered:
        """Replay a DEAD or POISONED task as a new generation.

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header.
            outbox_id (UUID): The task.
            expected_replay_count (int): The generation the admin is replaying.
            reason (str): A bounded reason code for the audit log.

        Returns:
            Recovered: The new state.
        """
        _check_reason(reason)
        await self._open(Job.REPLAY)
        async with self._identity.authorize(
            token, tenant_header, Permission.OUTBOX_RECOVER
        ) as request:
            principal = request.principal
            identity = principal.identity
            if not isinstance(identity, HumanIdentity):
                raise NotFoundError("recovery is for people")
            recovery = request.transaction.recovery()
            result = await _translate(recovery.replay(outbox_id, expected_replay_count, identity))
            await recovery.audit(
                principal.tenant_id,
                principal.subject_pseudonym,
                "outbox.replayed",
                outbox_id,
                reason,
                result.before,
                result.after,
            )
        if self._fast_path is not None:
            await self._fast_path.publish(result.envelope)
        return result

    async def fail(
        self,
        token: str,
        tenant_header: str | None,
        outbox_id: UUID,
        expected_replay_count: int,
        expected_failure_count: int,
        expected_lease_gen: int,
        reason: str,
    ) -> Recovered:
        """Record one failure on a stuck task that no worker holds.

        Args:
            token (str): The bearer access token.
            tenant_header (str | None): The ``X-Tenant`` header.
            outbox_id (UUID): The task.
            expected_replay_count (int): The generation the admin saw.
            expected_failure_count (int): The failure count the admin saw.
            expected_lease_gen (int): The lease generation the admin saw.
            reason (str): A bounded reason code for the audit log.

        Returns:
            Recovered: The new state.
        """
        _check_reason(reason)
        await self._open(Job.FAIL)
        async with self._identity.authorize(
            token, tenant_header, Permission.OUTBOX_RECOVER
        ) as request:
            principal = request.principal
            recovery = request.transaction.recovery()
            task = await recovery.peek(outbox_id)
            handler = self._handlers.get(task.envelope.event_type) if task else None
            lock, terminal = terminal_hooks(handler)
            if task is not None and lock is not None:
                await lock(task, recovery)  # business rows before the outbox row
            result = await _translate(
                recovery.fail(
                    outbox_id, expected_replay_count, expected_failure_count, expected_lease_gen
                )
            )
            if task is not None and terminal is not None and result.after == "DEAD":
                await terminal(task, recovery)  # atomic with the DEAD transition
            await recovery.audit(
                principal.tenant_id,
                principal.subject_pseudonym,
                "outbox.failed",
                outbox_id,
                reason,
                result.before,
                result.after,
            )
        return result

    async def _open(self, job: Job) -> None:
        try:
            await self._gate.check(job)
        except WindowClosedError as exc:
            raise ServiceUnavailableError(str(exc)) from None


async def _translate(action: Awaitable[Recovered]) -> Recovered:
    try:
        return await action
    except OutboxMissingError:
        raise NotFoundError("no such outbox row in this tenant") from None
    except OutboxMovedError:
        raise ConflictError("outbox row is not in the expected state") from None


def _check_reason(reason: str) -> None:
    if not _REASON.fullmatch(reason):
        raise InvalidRequestError("reason must be a lower-case code")
