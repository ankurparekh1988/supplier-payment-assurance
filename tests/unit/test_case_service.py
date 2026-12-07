"""The decision unit of work's order, against fakes (R89-03)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from spa.app.authz import HumanIdentity, Principal, Role
from spa.app.cases import (
    CaseDetail,
    CaseService,
    CaseSummary,
    LockedCase,
    StoredDecision,
    request_digest,
)
from spa.app.errors import IdempotencyConflictError, StepUpRequiredError
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.domain.cases import Decision

CASE = UUID(int=7)
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
PERSON = HumanIdentity(oid=UUID(int=1), tid=UUID(int=2), sid="sid")


@dataclass
class FakeTx:
    calls: list[str] = field(default_factory=list)
    stored: StoredDecision | None = None
    now_value: datetime = NOW

    async def lock_case(self, tenant_id: UUID, case_id: UUID) -> LockedCase:
        self.calls.append("lock_case")
        return LockedCase(case_id, "REVIEW_REQUIRED", 1, 1)

    async def now(self) -> datetime:
        self.calls.append("now")
        return self.now_value

    async def find_decision(self, *args: Any) -> StoredDecision | None:
        self.calls.append("find_decision")
        return self.stored

    async def current_build(self, *args: Any) -> UUID:
        self.calls.append("current_build")
        return UUID(int=9)

    async def insert_decision(self, row: dict[str, object]) -> None:
        self.calls.append("insert_decision")

    async def transition(self, *args: Any) -> int:
        self.calls.append("transition")
        return 1

    async def audit(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("audit")

    async def detail(self, case_id: UUID) -> CaseDetail:
        summary = CaseSummary(case_id, "SAME_SUPPLIER", "CONFIRMED_BY_HUMAN", "LOW", "1.00", 2,
                              "1.00", True, (), 2, 1)  # fmt: skip
        return CaseDetail(summary, UUID(int=3), None, None, (), 0, (), 0)

    async def page(self, *args: Any) -> list[dict[str, object]]:
        return []

    async def decision(self, decision_id: UUID) -> tuple[str, bool]:
        return ("NOT_DUPLICATE", True)


@dataclass
class FakeAuthorized:
    principal: Principal
    now: datetime
    transaction: Any


class FakeIdentity:
    def __init__(self, tx: FakeTx, step_up_at: datetime) -> None:
        self.tx = tx
        roles = frozenset({Role.ASSURANCE_ANALYST})
        pseudonym = "s1:" + "A" * 43
        self.principal = Principal(PERSON, pseudonym, UUID(int=5), roles, step_up_at=step_up_at)

    @asynccontextmanager
    async def authorize(self, *args: Any) -> AsyncIterator[FakeAuthorized]:
        self.tx.calls.append("authorize")

        class Wrapped:
            def cases(_self) -> FakeTx:  # noqa: N805
                return self.tx

        yield FakeAuthorized(self.principal, NOW, Wrapped())


def service(tx: FakeTx, step_up_at: datetime = NOW) -> CaseService:
    identity = FakeIdentity(tx, step_up_at)
    return CaseService(identity, Gate(LocalOpenWindow(), RunMode.NORMAL))  # type: ignore[arg-type]


async def test_the_decision_runs_lock_fresh_idempotency_currency_insert_transition_audit() -> None:
    tx = FakeTx()
    result = await service(tx).decide("t", None, CASE, Decision.NOT_DUPLICATE, 1, 1, uuid4())
    assert tx.calls == [
        "authorize", "lock_case", "now", "find_decision", "current_build", "insert_decision",
        "transition", "audit",
    ]  # fmt: skip
    assert result.replayed is False


async def test_freshness_is_checked_after_the_lock_wait_against_the_database_clock() -> None:
    tx = FakeTx(now_value=NOW + timedelta(minutes=16))  # the wait outlasted the sign-in
    with pytest.raises(StepUpRequiredError):
        await service(tx).decide("t", None, CASE, Decision.NOT_DUPLICATE, 1, 1, uuid4())
    assert "insert_decision" not in tx.calls


async def test_a_matching_replay_comes_before_any_version_check_and_a_mismatch_conflicts() -> None:
    key = uuid4()
    digest = request_digest(CASE, "NOT_DUPLICATE", 1, 1)
    tx = FakeTx(stored=StoredDecision(UUID(int=11), CASE, digest))
    result = await service(tx).decide("t", None, CASE, Decision.NOT_DUPLICATE, 1, 1, key)
    assert result.replayed and "current_build" not in tx.calls
    other = FakeTx(stored=StoredDecision(UUID(int=11), CASE, "0" * 64))
    with pytest.raises(IdempotencyConflictError):
        await service(other).decide("t", None, CASE, Decision.NOT_DUPLICATE, 1, 1, key)
